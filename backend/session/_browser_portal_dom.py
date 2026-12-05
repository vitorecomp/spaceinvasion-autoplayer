"""Portal SPA DOM probe script and diagnostic helpers for universe selection & Play clicks."""

from __future__ import annotations

from collections.abc import Mapping
import re

from backend.core.redaction import redact_text
from backend.session.auth import UniverseOption

EXCLUDED_PORTAL_LABELS: tuple[str, ...] = (
    *"switch wiki forum statistics statistik privacy datenschutz terms agb support logout abmelden".split(),
    *"campaigns kampagnen patchlog imprint impressum legal rules regeln settings einstellungen".split(),
    *"profile profil community discord facebook youtube instagram twitter register registrieren help hilfe".split(),
    "log out",
    "sign out",
    "patch log",
    "account transfer",
    "bitmeup app",
)

_EXCLUDED_RE: re.Pattern[str] = re.compile(
    r"(?:^|[^a-z0-9\u00c0-\u024f])(?:"
    + "|".join(re.escape(w) for w in EXCLUDED_PORTAL_LABELS)
    + r")(?:$|[^a-z0-9\u00c0-\u024f])",
    re.IGNORECASE,
)

PORTAL_DOM_PROBE_JS: str = r"""
return (function(mode, needle, uidStr, extraSiblings) {
  var PLAY_EXACT = {play:1, spielen:1, jouer:1, jogar:1, jugar:1, gioca:1, 'gra\u0107':1, grac:1, start:1};
  var PLAY_WORDS = ['play', 'spielen', 'jouer', 'jogar', 'jugar', 'gioca', 'gra\u0107', 'grac', 'start'];
  var EXCL_WORDS = [
    'switch', 'wiki', 'forum', 'statistics', 'statistik', 'privacy', 'datenschutz',
    'terms', 'agb', 'support', 'logout', 'log out', 'sign out', 'abmelden',
    'campaigns', 'kampagnen', 'patch log', 'patchlog', 'account transfer',
    'bitmeup app', 'imprint', 'impressum', 'legal', 'rules', 'regeln',
    'settings', 'einstellungen', 'profile', 'profil', 'community', 'discord',
    'facebook', 'youtube', 'instagram', 'twitter', 'register', 'registrieren', 'help', 'hilfe'
  ];
  var EXCL_HREF = [
    'wiki', 'forum', 'board.', 'support', 'privacy', 'terms', 'logout',
    'patchlog', 'patch-log', 'transfer', 'campaign', 'discord', 'facebook',
    'youtube', 'instagram', 'twitter', 'imprint', 'impressum', 'rules'
  ];
  var KNOWN_UNIS = ['retro', 'sirius', 'genesis', 'si2 endless', 'nexus', 'infinity', 'ecowars', 'dark gate'];
  function norm(s) { return String(s || '').replace(/\s+/g, ' ').trim().toLowerCase(); }
  function cleanLabel(s) {
    return norm(s).replace(/^[^a-z0-9\u00c0-\u024f]+|[^a-z0-9\u00c0-\u024f]+$/gi, '').trim();
  }
  function escRe(s) { return s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'); }
  function hasWord(text, word) {
    if (!text || !word) return false;
    return new RegExp('(?:^|[^a-z0-9_\\u00c0-\\u024f])' + escRe(word) + '(?:$|[^a-z0-9_\\u00c0-\\u024f])', 'i').test(text);
  }
  function elText(el) {
    var t = el.innerText || el.textContent || '';
    if (!t && el.tagName === 'INPUT') t = el.value || '';
    return norm(t);
  }
  function scopeText(el) {
    var parts = [elText(el)];
    var kids = el.children || [];
    for (var i = 0; i < kids.length; i++) {
      if (isVis(kids[i])) parts.push(elText(kids[i]));
    }
    return norm(parts.join(' '));
  }
  function elLabel(el) {
    var attr = el.getAttribute ? function(n) { return el.getAttribute(n) || ''; } : function() { return ''; };
    return norm([elText(el), attr('title'), attr('aria-label')].join(' '));
  }
  function isExcludedText(txt) {
    if (!txt) return false;
    for (var i = 0; i < EXCL_WORDS.length; i++) {
      if (hasWord(txt, EXCL_WORDS[i])) return true;
    }
    return false;
  }
  function isExcludedEl(el) {
    if (isExcludedText(elLabel(el))) return true;
    var href = norm(el.getAttribute && el.getAttribute('href'));
    if (href && href.indexOf('externallogin') === -1 && href.indexOf('instance=') === -1) {
      for (var j = 0; j < EXCL_HREF.length; j++) {
        if (href.indexOf(EXCL_HREF[j]) !== -1) return true;
      }
    }
    return false;
  }
  function isVis(el) {
    if (!el || el.isConnected === false || el.disabled === true) return false;
    if (el.getAttribute && (el.getAttribute('aria-hidden') === 'true' || el.getAttribute('aria-disabled') === 'true')) return false;
    var r = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
    if (!r || !(r.width > 1 && r.height > 1)) return false;
    for (var d = 0, cur = el; d < 8 && cur && cur.nodeType === 1; d++, cur = cur.parentElement) {
      var st = window.getComputedStyle ? window.getComputedStyle(cur) : null;
      if (st && (st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0)) return false;
    }
    return true;
  }
  function hasUidParam(s) {
    return Boolean(uidStr && s && new RegExp('(?:[?&]|\\b)instance=' + escRe(uidStr) + '(?:[^0-9]|$)', 'i').test(s));
  }
  function hasUidOnclick(s) {
    return Boolean(uidStr && s && (hasUidParam(s) || new RegExp('\\(\\s*' + escRe(uidStr) + '\\s*(?:[,)])').test(s)));
  }
  function hasDataUid(el) {
    if (!uidStr || !el || !el.getAttribute) return false;
    return String(el.getAttribute('data-instance') || el.getAttribute('data-universe-id') || '').trim() === uidStr;
  }
  function hasWrongUid(el) {
    if (!uidStr || !el || !el.getAttribute) return false;
    var href = String(el.getAttribute('href') || '');
    if (/instance=\d+/i.test(href) && !hasUidParam(href)) return true;
    var di = String(el.getAttribute('data-instance') || el.getAttribute('data-universe-id') || '').trim();
    return Boolean(di && di !== uidStr);
  }
  function hasPlayClass(el) {
    var cls = norm(typeof el.className === 'string' ? el.className : (el.getAttribute && el.getAttribute('class')));
    if (!cls) return false;
    var toks = cls.split(' ');
    for (var i = 0; i < toks.length; i++) {
      var t = toks[i];
      if (t === 'play' || t === 'btn-play' || t === 'play-btn' || t === 'sip-play' ||
          t === 'sip-playbig' || t === 'sip-playsmall' ||
          t === 'play-button' || t === 'button-play' || t === 'start-play') return true;
    }
    return false;
  }
  function isPlayText(el) {
    var raw = cleanLabel(elText(el));
    if (!raw && el.getAttribute) raw = cleanLabel(el.getAttribute('aria-label') || el.getAttribute('title') || '');
    if (!raw || raw.length > 32) return false;
    if (PLAY_EXACT[raw]) return true;
    var words = raw.split(' ');
    if (words.length <= 3) {
      for (var i = 0; i < PLAY_WORDS.length; i++) {
        if (words[0] === PLAY_WORDS[i] || words[words.length - 1] === PLAY_WORDS[i]) return true;
      }
    }
    return false;
  }
  function isDirectLaunchForUid(el) {
    if (!uidStr || isExcludedEl(el) || hasWrongUid(el)) return false;
    var href = String((el.getAttribute && el.getAttribute('href')) || '');
    var oncl = String((el.getAttribute && el.getAttribute('onclick')) || '');
    if (href && hasUidParam(href)) return true;
    if (oncl && hasUidParam(oncl)) return true;
    if (oncl && hasUidOnclick(oncl) && (norm(oncl).indexOf('externallogin') !== -1 || isPlayText(el) || hasPlayClass(el))) return true;
    return false;
  }
  function isPlayControl(el) {
    if (!isVis(el) || isExcludedEl(el) || hasWrongUid(el)) return false;
    if (isDirectLaunchForUid(el)) return true;
    var href = norm(el.getAttribute && el.getAttribute('href'));
    var oncl = norm(el.getAttribute && el.getAttribute('onclick'));
    if ((href && href.indexOf('externallogin') !== -1) || (oncl && oncl.indexOf('externallogin') !== -1)) return true;
    if (isPlayText(el)) return true;
    return hasPlayClass(el) && elText(el).length <= 24;
  }
  var needleNorm = norm(needle);
  var sibSeen = {};
  var sibs = [];
  function addSib(raw) {
    var s = norm(raw);
    if (!s || s === needleNorm || s.length < 2 || sibSeen[s] || hasWord(needleNorm, s)) return;
    sibSeen[s] = 1;
    sibs.push(s);
  }
  if (Array.isArray(extraSiblings)) {
    for (var si = 0; si < extraSiblings.length; si++) addSib(extraSiblings[si]);
  }
  var sp = window.SI_TPL && window.SI_TPL.startPortal;
  if (sp && Array.isArray(sp.instances)) {
    for (var sj = 0; sj < sp.instances.length; sj++) {
      if (sp.instances[sj] && sp.instances[sj].name) addSib(sp.instances[sj].name);
    }
  }
  for (var sk = 0; sk < KNOWN_UNIS.length; sk++) addSib(KNOWN_UNIS[sk]);
  var listHosts = document.querySelectorAll('#sip-tab-universe, aside, ul, ol, [class*="uni"], [class*="instance"]');
  for (var lh = 0; lh < listHosts.length; lh++) {
    var host = listHosts[lh];
    var kids = host.children || [];
    if (kids.length < 2) continue;
    var hostBtns = host.querySelectorAll ? host.querySelectorAll('a, button, [role="button"], input[type="submit"], input[type="button"], .sip-playbig, .sip-playsmall') : [];
    var hostHasPlay = false;
    for (var hb = 0; hb < hostBtns.length; hb++) {
      if (isPlayControl(hostBtns[hb])) { hostHasPlay = true; break; }
    }
    if (hostHasPlay) continue;
    var targetTag = '';
    for (var ki = 0; ki < kids.length; ki++) {
      var kt = cleanLabel(elText(kids[ki]));
      if (kt === needleNorm || (uidStr && hasDataUid(kids[ki]))) { targetTag = kids[ki].tagName; break; }
    }
    if (!targetTag) continue;
    for (var kj = 0; kj < kids.length; kj++) {
      if (kids[kj].tagName !== targetTag) continue;
      var stxt = cleanLabel(elText(kids[kj]));
      if (stxt && stxt.length >= 2 && stxt.length <= 28 && !PLAY_EXACT[stxt] && !isExcludedText(stxt) && stxt.indexOf(':') === -1) {
        addSib(stxt);
      }
    }
  }
  function hasAnySib(txt) {
    for (var i = 0; i < sibs.length; i++) {
      if (hasWord(txt, sibs[i])) return true;
    }
    return false;
  }
  function domDepth(el) {
    var d = 0, p = el;
    while (p && p.parentElement && d < 40) { d++; p = p.parentElement; }
    return d;
  }
  function elInfo(el, reason, score) {
    var cls = typeof el.className === 'string' ? el.className : String((el.getAttribute && el.getAttribute('class')) || '');
    return {
      el: el,
      reason: reason,
      score: score,
      tag: String(el.tagName || '').toLowerCase(),
      id: String(el.id || ''),
      cls: cls.slice(0, 80),
      text: elText(el).slice(0, 60),
      href: String((el.getAttribute && el.getAttribute('href')) || '').slice(0, 120)
    };
  }
  if (mode === 'find_play') {
    var sel = 'a, button, [role="button"], input[type="submit"], input[type="button"], .play, .btn-play, .play-btn, .sip-play, .sip-playbig, .sip-playsmall, .play-button, .button-play, [onclick]';
    var btns = Array.from(document.querySelectorAll(sel));
    var matched = [];
    var unscoped = [];
    var sawWrongUni = false;
    function evalPlayBtn(el) {
      if (!isPlayControl(el)) return;
      if (isDirectLaunchForUid(el)) {
        var ds = 10000 + (norm(el.getAttribute && el.getAttribute('href')).indexOf('externallogin') !== -1 ? 500 : 0) + (isPlayText(el) ? 200 : 0);
        matched.push({el: el, reason: 'direct_uid_launch', score: ds});
        return;
      }
      if (hasDataUid(el)) {
        matched.push({el: el, reason: 'play_data_instance', score: 9000 + (isPlayText(el) ? 200 : 0)});
        return;
      }
      var anc = el.parentElement;
      var foundScope = false;
      for (var depth = 1; depth <= 10 && anc && anc !== document.body && anc !== document.documentElement; depth++) {
        var atxt = scopeText(anc);
        var hasT = hasWord(atxt, needleNorm);
        var hasS = hasAnySib(atxt);
        var ancUid = hasDataUid(anc);
        if (hasS && !hasT) { sawWrongUni = true; foundScope = true; break; }
        if ((hasT || ancUid) && !hasS) {
          var sc = 5000 - depth * 120 - Math.min(elText(anc).length, 1000) + (isPlayText(el) ? 200 : 0) + (ancUid ? 500 : 0) + (isExcludedText(atxt) ? 0 : 150);
          matched.push({el: el, reason: 'play_scoped_card', score: sc});
          foundScope = true;
          break;
        }
        if (hasT && hasS) break;
        anc = anc.parentElement;
      }
      if (!foundScope) unscoped.push(el);
    }
    for (var bi = 0; bi < btns.length; bi++) evalPlayBtn(btns[bi]);
    if (matched.length === 0 && unscoped.length === 0) {
      var fallbackNodes = document.querySelectorAll('div, span');
      for (var fi = 0; fi < fallbackNodes.length; fi++) {
        var fn = fallbackNodes[fi];
        if (!fn || fn.children.length > 2 || !isVis(fn) || isExcludedEl(fn)) continue;
        if (!PLAY_EXACT[cleanLabel(elText(fn))]) continue;
        var fst = window.getComputedStyle ? window.getComputedStyle(fn) : null;
        if (fst && fst.cursor === 'pointer') evalPlayBtn(fn);
      }
    }
    if (matched.length > 0) {
      matched.sort(function(a, b) { return b.score - a.score; });
      return elInfo(matched[0].el, matched[0].reason, matched[0].score);
    }
    if (unscoped.length > 0 && !sawWrongUni) {
      var activeEls = document.querySelectorAll('[class*="active"], [class*="selected"], [aria-selected="true"], [aria-current="true"], [aria-current="page"]');
      var detailConfirmed = false;
      for (var ai = 0; ai < activeEls.length; ai++) {
        var ae = activeEls[ai];
        if (!isVis(ae)) continue;
        var aet = elText(ae);
        if (!aet || aet.length > 180) continue;
        if (hasAnySib(aet) && !hasWord(aet, needleNorm)) return {el: null, reason: 'sibling_active'};
        if (hasWord(aet, needleNorm) && !hasAnySib(aet)) detailConfirmed = true;
      }
      var heads = document.querySelectorAll('h1, h2, h3, [class*="detail"], [class*="hero"]');
      for (var hi = 0; hi < heads.length; hi++) {
        var he = heads[hi];
        if (!isVis(he) || (he.closest && he.closest('#sip-tab-universe'))) continue;
        var het = elText(he);
        if (!het || het.length > 260) continue;
        if (hasAnySib(het) && !hasWord(het, needleNorm)) return {el: null, reason: 'sibling_in_detail'};
        if (hasWord(het, needleNorm) && !hasAnySib(het)) detailConfirmed = true;
      }
      if (detailConfirmed) return elInfo(unscoped[0], 'play_detail_confirmed', 1000);
    }
    return {el: null, reason: sawWrongUni ? 'wrong_universe_play' : 'no_play_match'};
  }
  if (mode === 'find_card') {
    var vpArea = Math.max(1, (window.innerWidth || 1280) * (window.innerHeight || 800));
    var cardNodes = document.querySelectorAll(
      'button, a, [role="button"], [role="tab"], [role="option"], [data-instance], [data-universe-id], li, tr, .sip-uni, [class*="uni"], [class*="instance"], [class*="server"], [class*="world"], div, span'
    );
    var cards = [];
    for (var ci = 0; ci < cardNodes.length; ci++) {
      var cel = cardNodes[ci];
      if (!isVis(cel) || isExcludedEl(cel) || hasWrongUid(cel) || isPlayControl(cel)) continue;
      var ctxt = elText(cel);
      var onclC = String((cel.getAttribute && cel.getAttribute('onclick')) || '');
      var matchUid = hasDataUid(cel) || Boolean(uidStr && hasUidOnclick(onclC));
      if (!matchUid && (!ctxt || !hasWord(ctxt, needleNorm))) continue;
      if (hasAnySib(ctxt) || isExcludedText(ctxt) || ctxt.length > 220) continue;
      var cr = cel.getBoundingClientRect();
      if (cr.width * cr.height > vpArea * 0.45) continue;
      var innerBtns = cel.querySelectorAll ? cel.querySelectorAll('a, button, [role="button"], input[type="submit"], input[type="button"]') : [];
      var wrapsPlay = false;
      for (var ib = 0; ib < innerBtns.length; ib++) {
        if (innerBtns[ib] !== cel && isPlayControl(innerBtns[ib])) { wrapsPlay = true; break; }
      }
      if (wrapsPlay) continue;
      var tag = String(cel.tagName || '').toUpperCase();
      var role = norm(cel.getAttribute && cel.getAttribute('role'));
      var cst = window.getComputedStyle ? window.getComputedStyle(cel) : null;
      var isInteractive = (
        tag === 'BUTTON' || tag === 'A' || tag === 'LI' || tag === 'TR' ||
        role === 'button' || role === 'tab' || role === 'option' ||
        Boolean(cel.getAttribute && cel.getAttribute('onclick')) ||
        Boolean(cst && cst.cursor === 'pointer')
      );
      var inList = Boolean(cel.closest && cel.closest('#sip-tab-universe, aside, [class*="universe"], [class*="uni-list"], [class*="sidebar"]'));
      var descCount = cel.querySelectorAll ? cel.querySelectorAll('*').length : 0;
      var cscore = 2000
        + (matchUid ? 800 : 0)
        + (inList ? 500 : 0)
        + (cleanLabel(ctxt) === needleNorm ? 400 : 0)
        + (isInteractive ? 350 : 0)
        + domDepth(cel) * 30
        - Math.min(ctxt.length, 300) * 3
        - Math.min(descCount, 50) * 15;
      cards.push({el: cel, score: cscore});
    }
    if (cards.length > 0) {
      cards.sort(function(a, b) { return b.score - a.score; });
      return elInfo(cards[0].el, 'universe_card', cards[0].score);
    }
    return {el: null, reason: 'no_universe_card'};
  }
  return {el: null, reason: 'unknown_mode'};
})(arguments[0], arguments[1], arguments[2], arguments[3]);
"""


def is_excluded_portal_text(text: str) -> bool:
    """Return True if `text` matches a non-play portal nav/account label (Switch, Wiki, Forum, etc.)."""
    return bool(text and _EXCLUDED_RE.search(text))


def matches_uid_in_attr(attr_val: str, uid: int) -> bool:
    """Return True if `attr_val` references exact universe `uid` (without colliding e.g. `3` vs `31`)."""
    if not attr_val:
        return False
    uid_s = re.escape(str(uid))
    return bool(
        re.search(rf"(?:[?&]|\b)instance={uid_s}(?:[^0-9]|$)", attr_val, re.IGNORECASE)
        or re.search(rf"\(\s*{uid_s}\s*(?:[,)])", attr_val)
    )


def is_entered_game_url(url: str) -> bool:
    """Return True when `url` points to a SpaceInvasion game shell (`indexGame.es` or `://uni...`)."""
    low = (url or "").strip().lower()
    return "indexgame.es" in low or "://uni" in low


def format_portal_click_diag(matched: UniverseOption, meta: Mapping[str, object]) -> str:
    """Format a redacted single-line diagnostic summary for portal universe selection/Play clicks."""
    raw = (
        f"universe={matched.label!r} uid={matched.universe_id} "
        f"reason={meta.get('reason', '')!r} tag={meta.get('tag', '')!r} "
        f"id={meta.get('id', '')!r} class={meta.get('cls', '')!r} "
        f"text={meta.get('text', '')!r} href={meta.get('href', '')!r}"
    )
    return redact_text(raw)


__all__ = [
    "EXCLUDED_PORTAL_LABELS",
    "PORTAL_DOM_PROBE_JS",
    "format_portal_click_diag",
    "is_entered_game_url",
    "is_excluded_portal_text",
    "matches_uid_in_attr",
]
