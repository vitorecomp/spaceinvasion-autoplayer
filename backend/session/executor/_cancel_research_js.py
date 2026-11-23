"""Read-only JavaScript probes for `cancel_research` handler inspection and DOM snapshotting."""

from __future__ import annotations

# Read-only probe: reads String(handleAbortRequest) in main or top plus up to 5 named callees.
INSPECT_ABORT_HANDLER_JS: str = """
return (function() {
  var MAX_LEN = 6000;
  var MAX_CALLEES = 5;
  var where = 'missing';
  var fn = null;
  var ownerWin = window;
  try {
    if (typeof handleAbortRequest === 'function') {
      fn = handleAbortRequest;
      where = 'main';
      ownerWin = window;
    }
  } catch (e) {}
  if (!fn) {
    try {
      if (window.top && typeof window.top.handleAbortRequest === 'function') {
        fn = window.top.handleAbortRequest;
        where = 'top';
        ownerWin = window.top;
      }
    } catch (e) {}
  }
  if (!fn) {
    return {where: 'missing', source: null, callees: {}};
  }
  var src = String(fn).slice(0, MAX_LEN);
  var skip = {
    'if': 1, 'for': 1, 'while': 1, 'switch': 1, 'catch': 1, 'function': 1,
    'return': 1, 'typeof': 1, 'new': 1, 'void': 1, 'delete': 1, 'throw': 1,
    'handleAbortRequest': 1, 'alert': 1, 'confirm': 1, 'prompt': 1,
    'parseInt': 1, 'parseFloat': 1, 'String': 1, 'Number': 1, 'Boolean': 1,
    'Array': 1, 'Object': 1, 'RegExp': 1, 'Date': 1, 'Math': 1, 'JSON': 1,
    'encodeURIComponent': 1, 'decodeURIComponent': 1, 'setTimeout': 1,
    'setInterval': 1, 'clearTimeout': 1, 'clearInterval': 1, 'isNaN': 1
  };
  var wins = [ownerWin];
  try { if (window && wins.indexOf(window) === -1) wins.push(window); } catch (e) {}
  try { if (window.top && wins.indexOf(window.top) === -1) wins.push(window.top); } catch (e) {}
  try { if (window.parent && wins.indexOf(window.parent) === -1) wins.push(window.parent); } catch (e) {}
  function resolvePath(path) {
    var parts = path.split('.');
    for (var w = 0; w < wins.length; w++) {
      var cur = wins[w];
      var start = 0;
      if (parts[0] === 'window' || parts[0] === 'self') {
        start = 1;
      } else if (parts[0] === 'top') {
        try { cur = window.top; } catch (e) { continue; }
        start = 1;
      } else if (parts[0] === 'parent') {
        try { cur = window.parent; } catch (e) { continue; }
        start = 1;
      }
      var ok = Boolean(cur);
      for (var i = start; ok && i < parts.length; i++) {
        try { cur = cur[parts[i]]; } catch (e) { ok = false; }
        if (cur === null || cur === undefined) ok = false;
      }
      if (ok && typeof cur === 'function') {
        var csrc = String(cur);
        if (csrc.indexOf('[native code]') === -1) {
          return csrc.slice(0, MAX_LEN);
        }
      }
    }
    return null;
  }
  var callees = {};
  var count = 0;
  var re = /(?:^|[^A-Za-z0-9_$.])([A-Za-z_$][A-Za-z0-9_$]*(?:\\.[A-Za-z_$][A-Za-z0-9_$]*)*)\\s*\\(/g;
  var m;
  while ((m = re.exec(src)) !== null && count < MAX_CALLEES) {
    var name = m[1];
    if (!name || skip[name] || callees[name]) continue;
    var resolved = resolvePath(name);
    if (resolved) {
      callees[name] = resolved;
      count += 1;
    }
  }
  return {where: where, source: src, callees: callees};
})();
"""

# Read-only visible-element snapshot for before/after DOM diffing in one document.
DOC_VISIBLE_SNAPSHOT_JS: str = """
return (function() {
  var out = [];
  var nodes = document.querySelectorAll(
    'dialog, [role="dialog"], [role="alertdialog"], div, section, form, p, span, a, button, input, label, h1, h2, h3, h4, td, th, li'
  );
  for (var i = 0; i < nodes.length && out.length < 5000; i++) {
    var el = nodes[i];
    try {
      var st = window.getComputedStyle(el);
      if (!st || st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') continue;
      var rect = el.getBoundingClientRect();
      if (rect.width <= 0 && rect.height <= 0 && el.getClientRects().length === 0) continue;
      var tag = String(el.tagName || '').toLowerCase();
      var id = String(el.id || '');
      var cls = (typeof el.className === 'string') ? el.className.trim() : '';
      var isInteractive = (tag === 'a' || tag === 'button' || tag === 'input');
      var rawTxt = String(el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
      if (!isInteractive && !id && !cls && !rawTxt) continue;
      out.push({
        tag: tag,
        id: id.slice(0, 120),
        cls: cls.slice(0, 160),
        text: rawTxt.slice(0, 120),
        href: isInteractive ? String(el.getAttribute('href') || '').slice(0, 240) : '',
        onclick: isInteractive ? String(el.getAttribute('onclick') || '').slice(0, 240) : ''
      });
    } catch (e) {}
  }
  return out;
})();
"""

# Read-only probe: checks whether top.showConfirm is defined as a function.
HAS_TOP_SHOW_CONFIRM_JS: str = """
return (function() {
  try {
    return Boolean(window.top && typeof window.top.showConfirm === 'function');
  } catch (e) {
    return false;
  }
})();
"""

# Read-only probe evaluated in the top document: checks visibility and outerHTML of `#si.abortwarn`.
INSPECT_ABORT_LAYER_JS: str = """
return (function() {
  try {
    var el = document.getElementById('si.abortwarn');
    if (!el) return {exists: false, visible: false, html: null};
    var st = window.getComputedStyle(el);
    var visible = Boolean(st && st.display !== 'none' && st.visibility !== 'hidden');
    var html = String(el.outerHTML || '').slice(0, 4000);
    return {exists: true, visible: visible, html: html};
  } catch (e) {
    return {exists: false, visible: false, html: null};
  }
})();
"""
