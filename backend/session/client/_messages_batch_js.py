"""Batched JavaScript probes and selectors for SpaceInvasion inbox page controls."""

from __future__ import annotations

from typing import cast

from selenium.webdriver.common.by import By
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.support.ui import Select

from backend.session.client._protocols import (
    SELENIUM_NAV_ERRORS,
    WebDriverLike,
    WebElementLike,
    is_real_selenium_driver,
)

PAGE_SIZE_SELECT_JS: str = """
var target = String(arguments[0] || '');
var skip = {todo: 1, todo_top: 1, filter_battle_own: 1, planet: 1};
var std = {'10': 1, '25': 1, '50': 1, '75': 1, '100': 1};
var isVis = function(el) {
  if (!el) return false;
  var r = el.getClientRects ? el.getClientRects().length : 0;
  return Boolean((el.offsetWidth || el.offsetHeight || r) && getComputedStyle(el).visibility !== 'hidden');
};
var selects = document.querySelectorAll('select');
for (var i = 0; i < selects.length; i++) {
  var sel = selects[i];
  var nm = String(sel.getAttribute('name') || '').trim().toLowerCase();
  if (skip[nm] || !isVis(sel)) continue;
  var opts = sel.options || [];
  var hasStd = false, hasTarget = false, targetSelected = false;
  for (var j = 0; j < opts.length; j++) {
    var o = opts[j];
    var v = String(o.getAttribute('value') || o.text || '').trim();
    if (std[v]) hasStd = true;
    if (v === target) { hasTarget = true; if (o.selected) targetSelected = true; }
  }
  if (hasStd && hasTarget) {
    return targetSelected ? {status: 'already', el: null} : {status: 'select', el: sel};
  }
}
return {status: 'none', el: null};
"""

DELETE_PREP_JS: str = """
var targetIds = arguments[0] || [];
var allPersisted = Boolean(arguments[1]);
var maxClicks = Math.max(0, Number(arguments[2] || 0));
var tset = Object.create(null);
for (var i = 0; i < targetIds.length; i++) tset[String(targetIds[i])] = true;
var isVis = function(el) {
  if (!el) return false;
  var r = el.getClientRects ? el.getClientRects().length : 0;
  return Boolean((el.offsetWidth || el.offsetHeight || r) && getComputedStyle(el).visibility !== 'hidden');
};
var form = document.querySelector('form[name="messages"]');
if (!form || !isVis(form)) {
  var forms = document.querySelectorAll('form');
  for (var fIdx = 0; fIdx < forms.length; fIdx++) {
    var f = forms[fIdx];
    if (!isVis(f)) continue;
    if (f.querySelector('select[name="todo_top"], select[name="todo"], input[name^="check_"]')) {
      form = f; break;
    }
  }
}
if (!form || !isVis(form)) return {ok: false, reason: 'no_form'};
var findFirstVisEnabled = function(sels) {
  for (var k = 0; k < sels.length; k++) {
    var list = form.querySelectorAll(sels[k]);
    for (var m = 0; m < list.length; m++) {
      var b = list[m];
      if (isVis(b) && !b.disabled) return b;
    }
  }
  return null;
};
var subTop = findFirstVisEnabled(['input[name="todoTopGo"]', 'input[type="submit"]', 'button[type="submit"]', 'button']);
var subBot = findFirstVisEnabled(['input[type="submit"]', 'button[type="submit"]', 'button']);
if (!subTop && !subBot) return {ok: false, reason: 'no_submit'};
var saTokens = ['checktop', 'js-msg-all', 'allmessages', 'checkall', 'selectall', 'markall', 'toggleall', 'all_msg', 'setall'];
var idRe = /(?:^check[_-]|(?:del|delete|msg|message|id)\\[)(\\d{1,20})/i;
var primarySA = null, fallbackSA = null, firstRow = null, rowCount = 0;
var allRowIds = [], alreadyChecked = [], toClickEls = [], toClickIds = [];
var keepEls = [], keepIds = [], persistedOnPage = 0;
var cbs = form.querySelectorAll('input[type="checkbox"]');
for (var cIdx = 0; cIdx < cbs.length; cIdx++) {
  var cb = cbs[cIdx];
  if (!isVis(cb)) continue;
  var nm = String(cb.getAttribute('name') || '').trim();
  var cid = String(cb.getAttribute('id') || '').trim();
  var nmL = nm.toLowerCase(), cidL = cid.toLowerCase();
  var clsL = String(cb.getAttribute('class') || '').toLowerCase();
  var ocL = String(cb.getAttribute('onclick') || '').toLowerCase();
  var ochL = String(cb.getAttribute('onchange') || '').toLowerCase();
  var ttlL = String(cb.getAttribute('title') || '').toLowerCase();
  var isSA = (nmL === 'check' || nmL === 'checktop' || cidL === 'check' || cidL === 'checktop');
  if (!isSA) {
    var blob = nmL + ' ' + cidL + ' ' + clsL + ' ' + ocL + ' ' + ochL + ' ' + ttlL;
    for (var t = 0; t < saTokens.length; t++) {
      if (blob.indexOf(saTokens[t]) !== -1) { isSA = true; break; }
    }
  }
  if (isSA) {
    var isTop = (nmL === 'checktop' || cidL === 'checktop' || clsL.indexOf('js-msg-all-top') !== -1);
    if (isTop) { if (!primarySA) primarySA = cb; }
    else { if (!fallbackSA) fallbackSA = cb; }
    continue;
  }
  rowCount++;
  if (!firstRow) firstRow = cb;
  var mid = '';
  var m1 = idRe.exec(nm) || idRe.exec(cid);
  if (m1) mid = m1[1];
  else {
    var val = String(cb.getAttribute('value') || '').trim();
    if (/^\\d+$/.test(val) && val !== '0' && val !== '1') mid = val;
  }
  if (mid) allRowIds.push(mid);
  if (allPersisted) continue;
  if (!mid || !tset[mid]) {
    keepEls.push(cb);
    keepIds.push(mid);
    continue;
  }
  persistedOnPage++;
  if (cb.checked) alreadyChecked.push(mid);
  else if (toClickEls.length < maxClicks) { toClickEls.push(cb); toClickIds.push(mid); }
}
var selectAllEl = primarySA || fallbackSA;
var selectAllFallback = (primarySA && fallbackSA && fallbackSA !== primarySA) ? fallbackSA : null;
var ddNodes = form.querySelectorAll('select[name="todo_top"], select[name="todo"]');
var ddTargets = [];
for (var dIdx = 0; dIdx < ddNodes.length; dIdx++) {
  if (isVis(ddNodes[dIdx]) && ddTargets.indexOf(ddNodes[dIdx]) === -1) ddTargets.push(ddNodes[dIdx]);
}
if (!ddTargets.length) {
  var allDd = form.querySelectorAll('select');
  for (var aIdx = 0; aIdx < allDd.length; aIdx++) {
    if (isVis(allDd[aIdx])) { ddTargets.push(allDd[aIdx]); break; }
  }
}
if (!ddTargets.length) return {ok: false, reason: 'no_select'};
var selects = [], preferTop = false;
for (var sIdx = 0; sIdx < ddTargets.length; sIdx++) {
  var selEl = ddTargets[sIdx], opts = selEl.options || [], chosen = null, exactVal = true;
  for (var oIdx = 0; oIdx < opts.length; oIdx++) {
    var o = opts[oIdx], ovU = String(o.getAttribute('value') || '').trim().toUpperCase();
    if (ovU === 'DELETED' || ovU === 'DELETE' || ovU === 'DEL') { chosen = o; exactVal = true; break; }
  }
  if (!chosen) {
    for (var o2 = 0; o2 < opts.length; o2++) {
      var opt2 = opts[o2];
      var ov2 = String(opt2.getAttribute('value') || '').trim().toUpperCase();
      var txt2 = String(opt2.text || '').trim().toLowerCase();
      if (ov2.indexOf('ALL') !== -1 || txt2.indexOf('all ') !== -1 || txt2.indexOf('alle ') !== -1) continue;
      if (txt2.indexOf('delete marked') !== -1 || txt2.indexOf('markierte löschen') !== -1
          || txt2.indexOf('markierte loeschen') !== -1 || txt2.indexOf('delete') !== -1) {
        chosen = opt2; exactVal = false; break;
      }
    }
  }
  if (!chosen) return {ok: false, reason: 'no_deleted_option'};
  if (String(selEl.getAttribute('name') || '').trim() === 'todo_top') preferTop = true;
  selects.push({
    el: selEl, opt_el: chosen, value: String(chosen.getAttribute('value') || ''),
    exact: exactVal, already: Boolean(chosen.selected)
  });
}
return {
  ok: true, form_el: form, submit_el: preferTop ? (subTop || subBot) : (subBot || subTop),
  prefer_top: preferTop, selects: selects, select_all_el: selectAllEl,
  select_all_checked: Boolean(selectAllEl && selectAllEl.checked),
  select_all_fallback_el: selectAllFallback, first_row_el: firstRow, row_count: rowCount,
  all_row_ids: allRowIds, already_checked_ids: alreadyChecked,
  to_click_els: toClickEls, to_click_ids: toClickIds,
  keep_els: keepEls, keep_ids: keepIds, persisted_on_page: persistedOnPage
};
"""

VERIFY_INVERTED_STATE_JS: str = """
var form = arguments[0];
var targetIds = arguments[1] || [];
var tset = Object.create(null);
for (var i = 0; i < targetIds.length; i++) tset[String(targetIds[i])] = true;
var isVis = function(el) {
  if (!el) return false;
  var r = el.getClientRects ? el.getClientRects().length : 0;
  return Boolean((el.offsetWidth || el.offsetHeight || r) && getComputedStyle(el).visibility !== 'hidden');
};
if (!form || !form.isConnected) {
  form = document.querySelector('form[name="messages"]');
}
if (!form) return {ok: false, reason: 'no_form', checked_ids: [], unsafe_els: [], unsafe_ids: []};
var saTokens = ['checktop', 'js-msg-all', 'allmessages', 'checkall', 'selectall', 'markall', 'toggleall', 'all_msg', 'setall'];
var idRe = /(?:^check[_-]|(?:del|delete|msg|message|id)\\[)(\\d{1,20})/i;
var checkedIds = [], unsafeEls = [], unsafeIds = [];
var cbs = form.querySelectorAll('input[type="checkbox"]');
for (var cIdx = 0; cIdx < cbs.length; cIdx++) {
  var cb = cbs[cIdx];
  if (!isVis(cb)) continue;
  var nm = String(cb.getAttribute('name') || '').trim();
  var cid = String(cb.getAttribute('id') || '').trim();
  var nmL = nm.toLowerCase(), cidL = cid.toLowerCase();
  var clsL = String(cb.getAttribute('class') || '').toLowerCase();
  var ocL = String(cb.getAttribute('onclick') || '').toLowerCase();
  var ochL = String(cb.getAttribute('onchange') || '').toLowerCase();
  var ttlL = String(cb.getAttribute('title') || '').toLowerCase();
  var isSA = (nmL === 'check' || nmL === 'checktop' || cidL === 'check' || cidL === 'checktop');
  if (!isSA) {
    var blob = nmL + ' ' + cidL + ' ' + clsL + ' ' + ocL + ' ' + ochL + ' ' + ttlL;
    for (var t = 0; t < saTokens.length; t++) {
      if (blob.indexOf(saTokens[t]) !== -1) { isSA = true; break; }
    }
  }
  if (isSA) continue;
  if (!cb.checked) continue;
  var mid = '';
  var m1 = idRe.exec(nm) || idRe.exec(cid);
  if (m1) mid = m1[1];
  else {
    var val = String(cb.getAttribute('value') || '').trim();
    if (/^\\d+$/.test(val) && val !== '0' && val !== '1') mid = val;
  }
  if (!mid || !tset[mid]) {
    unsafeEls.push(cb);
    unsafeIds.push(mid);
  } else {
    checkedIds.push(mid);
  }
}
return {ok: true, checked_ids: checkedIds, unsafe_els: unsafeEls, unsafe_ids: unsafeIds};
"""

VERIFY_ROW_CHECKED_JS: str = """
var firstEl = arguments[0];
if (firstEl && firstEl.isConnected && firstEl.type === 'checkbox') return Boolean(firstEl.checked);
var form = document.querySelector('form[name="messages"]') || document;
var cbs = form.querySelectorAll('input[type="checkbox"]');
for (var i = 0; i < cbs.length; i++) {
  var cb = cbs[i];
  var nm = String(cb.getAttribute('name') || '').toLowerCase();
  var cid = String(cb.getAttribute('id') || '').toLowerCase();
  if (nm === 'check' || nm === 'checktop' || cid === 'check' || cid === 'checktop') continue;
  if (cb.offsetWidth || cb.offsetHeight || cb.getClientRects().length) return Boolean(cb.checked);
}
return false;
"""


def find_page_size_select_el(driver: WebDriverLike, target_str: str) -> WebElementLike | None:
    """Locate the inbox page-size `<select>` if present and not already on `target_str`."""
    if is_real_selenium_driver(driver):
        try:
            res = driver.execute_script(PAGE_SIZE_SELECT_JS, target_str)
        except SELENIUM_NAV_ERRORS:
            return None
        if isinstance(res, dict) and res.get("status") == "select" and res.get("el") is not None:
            return cast(WebElementLike, res["el"])
        return None

    skip_names = {"todo", "todo_top", "filter_battle_own", "planet"}
    std_opts = {"10", "25", "50", "75", "100"}
    for cand in driver.find_elements(By.CSS_SELECTOR, "select"):
        try:
            nm = str(cand.get_attribute("name") or "").strip().lower()
            if nm in skip_names or not cand.is_displayed():
                continue
            sel_obj = Select(cast(WebDriver, cand))  # type: ignore[arg-type]
            vals = [str(o.get_attribute("value") or o.text or "").strip() for o in sel_obj.options]
            if target_str in vals and (std_opts & set(vals)):
                if any(
                    o.is_selected() and str(o.get_attribute("value") or o.text or "").strip() == target_str
                    for o in sel_obj.options
                ):
                    return None
                return cand
        except SELENIUM_NAV_ERRORS:
            continue
    return None


__all__ = [
    "DELETE_PREP_JS",
    "PAGE_SIZE_SELECT_JS",
    "VERIFY_INVERTED_STATE_JS",
    "VERIFY_ROW_CHECKED_JS",
    "find_page_size_select_el",
]
