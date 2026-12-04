"""Compact read-only 2D Galaxy DOM probe & minimal HTML synthesis (~5-10 KB vs 432 KB `page_source`)."""

from __future__ import annotations

from collections.abc import Mapping
import contextlib
from dataclasses import dataclass
import html as html_mod
import json
import re
from typing import Final, Protocol, runtime_checkable

from backend.core.coercion import coerce_int
from backend.core.coords import normalize_coords
from backend.session.client._protocols import SELENIUM_NAV_ERRORS, WebDriverLike

_EVENT_IMG_RE = re.compile(r"/img/planet/planet_7\d+_small\.gif", re.IGNORECASE)
_TEXTAREA_CLOSE_RE = re.compile(r"</textarea", re.IGNORECASE)
_JSON_ELEMENT_BODY_RE = re.compile(
    r"""<(?P<tag>textarea|script|div)\b[^>]*\bid\s*=\s*["']json-element["'][^>]*>(.*?)</(?P=tag)>""",
    re.IGNORECASE | re.DOTALL,
)
_MAX_HITS_HTML_CHARS: int = 262_144


class _GalaxyDomSyncProto(Protocol):
    def sync_galaxy_json_textarea(self) -> None: ...


@runtime_checkable
class _HasRecordBoundsProto(Protocol):
    def record_universe_bounds(
        self,
        *,
        max_galaxies: object = None,
        max_system: object = None,
        html: str = "",
    ) -> tuple[int | None, int | None]: ...


class _PageGuardsProto(Protocol):
    def check_page_guards(self, html: str) -> None: ...


# Strictly read-only inspector: zero clicks, zero DOM mutations, zero event dispatches.
_COMPACT_GALAXY_PROBE_JS: Final[str] = (
    "var includeHits = Boolean(arguments[0]);"
    "function isVis(el) {"
    "  if (!el) return false;"
    "  var cur = el;"
    "  while (cur && cur.nodeType === 1) {"
    "    if (cur.hidden || cur.getAttribute('aria-hidden') === 'true') return false;"
    "    var st = window.getComputedStyle ? window.getComputedStyle(cur) : cur.style;"
    "    if (st && (st.display === 'none' || st.visibility === 'hidden' || st.visibility === 'collapse' || st.opacity === '0')) return false;"
    "    cur = cur.parentElement;"
    "  }"
    "  var r = el.getBoundingClientRect ? el.getBoundingClientRect() : null;"
    "  if (r && r.width === 0 && r.height === 0) {"
    "    var cr = el.getClientRects ? el.getClientRects() : null;"
    "    if (!cr || cr.length === 0) return false;"
    "  }"
    "  return true;"
    "}"
    "function firstVis(sel) {"
    "  var list = document.querySelectorAll(sel);"
    "  for (var i = 0; i < list.length; i++) { if (isVis(list[i])) return list[i]; }"
    "  return null;"
    "}"
    "function txtOf(el) {"
    "  if (!el) return '';"
    "  return String(el.textContent || '').trim();"
    "}"
    "var href = String(location.href || '');"
    "var is2d = Boolean(document.querySelector('#flight-spy, #galaxy-bar, .planet-hit'));"
    "var capSels = ['#si-captcha-gate', '.cf-turnstile', '[class*=\"cf-turnstile\"]', '.cf-challenge',"
    "  '[id*=\"cf-challenge\"]', '[class*=\"cf-challenge\"]', '.g-recaptcha', '[class*=\"g-recaptcha\"]',"
    "  '.h-captcha', '[class*=\"h-captcha\"]', 'iframe[src*=\"challenges.cloudflare.com\"]'];"
    "var capVis = false;"
    "for (var ci = 0; ci < capSels.length; ci++) {"
    "  if (firstVis(capSels[ci])) { capVis = true; break; }"
    "}"
    "var titleLow = String(document.title || '').toLowerCase();"
    "if (titleLow.indexOf('just a moment') !== -1 || titleLow.indexOf('attention required!') !== -1) capVis = true;"
    "var bodyLow = (document.body && document.body.textContent ? document.body.textContent : '').toLowerCase();"
    "if (!capVis && (bodyLow.indexOf('sicherheitsprüfung') !== -1 || bodyLow.indexOf('sicherheitspruefung') !== -1"
    "  || bodyLow.indexOf('confirm that you are not a bot') !== -1 || bodyLow.indexOf('dass du kein bot bist') !== -1"
    "  || bodyLow.indexOf('checking your browser') !== -1)) capVis = true;"
    "var pvErr = firstVis('#pageview-error');"
    "var pvAmt = pvErr ? txtOf(firstVis('#pageview-amount')) : '';"
    "var throttled = Boolean((pvErr && pvAmt) || (bodyLow.indexOf('made more than') !== -1 && bodyLow.indexOf('page views') !== -1));"
    "var portalRedirect = Boolean(firstVis('#bitmeup-login, #sip-tab-universe')"
    "  || (window.SI_TPL && window.SI_TPL.startPortal));"
    "var g = 0, s = 0, maxG = null, maxS = null, rawJson = '';"
    "if (window.si && typeof window.si === 'object') {"
    "  var resPos = (window.si.result && window.si.result.position) ? window.si.result.position : {};"
    "  g = Number(resPos.galaxy || window.si.galaxy || 0) || 0;"
    "  s = Number(resPos.system || resPos.sun || window.si.sun || window.si.system || 0) || 0;"
    "  if (Number(window.si.maxGalaxies || 0) > 0) maxG = Number(window.si.maxGalaxies);"
    "  if (Number(window.si.maxSystem || window.si.maxSun || 0) > 0) maxS = Number(window.si.maxSystem || window.si.maxSun);"
    "  if (window.si.result && window.si.result.planets && typeof window.si.result.planets === 'object') {"
    "    try {"
    "      var rawPl = window.si.result.planets;"
    "      var outPl = {};"
    "      var isArr = Array.isArray(rawPl);"
    "      for (var pk in rawPl) {"
    "        if (!Object.prototype.hasOwnProperty.call(rawPl, pk)) continue;"
    "        var item = rawPl[pk];"
    "        if (item && typeof item === 'object') {"
    "          var copy = {};"
    "          for (var ik in item) {"
    "            if (Object.prototype.hasOwnProperty.call(item, ik) && typeof item[ik] !== 'function') copy[ik] = item[ik];"
    "          }"
    "          outPl[String(Number(pk) + (isArr ? 1 : 0))] = copy;"
    "        }"
    "      }"
    "      var posObj = Object.assign({}, resPos);"
    "      if (!posObj.galaxy && g > 0) posObj.galaxy = g;"
    "      if (!posObj.system && !posObj.sun && s > 0) posObj.system = s;"
    "      rawJson = JSON.stringify({position: posObj, planets: outPl});"
    "    } catch (_e) { rawJson = ''; }"
    "  }"
    "}"
    "if (!rawJson) {"
    "  var jEl = document.querySelector('#json-element');"
    "  if (jEl) {"
    "    var jRaw = String(jEl.value || jEl.textContent || '').trim();"
    "    if (jRaw && jRaw.charAt(0) === '{') {"
    "      rawJson = jRaw;"
    "      if (!g || !s) {"
    "        try {"
    "          var pj = JSON.parse(jRaw);"
    "          var ppos = (pj && pj.position && typeof pj.position === 'object') ? pj.position : pj;"
    "          if (!g && ppos) g = Number(ppos.galaxy || ppos.gal || 0) || 0;"
    "          if (!s && ppos) s = Number(ppos.system || ppos.sun || 0) || 0;"
    "        } catch (_e2) {}"
    "      }"
    "    }"
    "  }"
    "}"
    "var galEl = document.querySelector('#fa-gal');"
    "var sunEl = document.querySelector('#fa-sun');"
    "if (!g && galEl) g = Number(galEl.value || 0) || 0;"
    "if (!s && sunEl) s = Number(sunEl.value || 0) || 0;"
    "var originCoords = txtOf(firstVis('#planet-coords')) || txtOf(document.querySelector('#planet-coords'));"
    "var hitsHtml = '';"
    "var hitsTruncated = false;"
    "if (includeHits && is2d && !capVis && !throttled && !portalRedirect) {"
    "  var hits = document.querySelectorAll('div.planet-hit');"
    "  var parts = [], totalLen = 0;"
    "  for (var hi = 0; hi < hits.length; hi++) {"
    "    var hitEl = hits[hi], oh = String(hitEl.outerHTML || '');"
    "    if (oh.length > 2048 && hitEl.querySelector && hitEl.querySelector('svg,canvas,script,style')) {"
    "      var cl = hitEl.cloneNode(true), rm = cl.querySelectorAll('svg,canvas,script,style');"
    "      for (var ri = 0; ri < rm.length; ri++) rm[ri].parentNode && rm[ri].parentNode.removeChild(rm[ri]);"
    "      oh = String(cl.outerHTML || '');"
    "    }"
    "    if (totalLen + oh.length > 262144) { hitsHtml = ''; parts = []; hitsTruncated = true; break; }"
    "    parts.push(oh);"
    "    totalLen += oh.length;"
    "  }"
    "  if (parts.length) hitsHtml = parts.join('');"
    "}"
    "var hasNon2dTable = Boolean(!is2d && document.querySelector('table')"
    "  && (href.toLowerCase().indexOf('internalgalaxy') !== -1"
    '      || document.querySelector(\'form[action*="internalGalaxy" i], input[name="galaxy"], select[name="galaxy"]\')));'
    "return {"
    "  _ok: true,"
    "  is_2d: is2d,"
    "  href: href,"
    "  g: g,"
    "  s: s,"
    "  max_g: maxG,"
    "  max_s: maxS,"
    "  origin_coords: originCoords,"
    "  captcha_visible: capVis,"
    "  throttled: throttled,"
    "  portal_redirect: portalRedirect,"
    "  raw_json: rawJson,"
    "  hits_html: hitsHtml,"
    "  hits_truncated: hitsTruncated,"
    "  has_non_2d_table: hasNon2dTable"
    "};"
)


@dataclass(frozen=True)
class CompactGalaxyProbe:
    """Compact read-only snapshot of `F_Hauptframe` 2D Galaxy state (~5-10 KB)."""

    is_2d: bool
    href: str
    g: int
    s: int
    max_g: int | None
    max_s: int | None
    origin_coords: str
    captcha_visible: bool
    throttled: bool
    portal_redirect: bool
    raw_json: str
    hits_html: str = ""
    has_non_2d_table: bool = False
    hits_truncated: bool = False


def probe_compact_galaxy_dom(driver: WebDriverLike, *, include_hits: bool = False) -> CompactGalaxyProbe | None:
    """Run compact read-only JS probe on `F_Hauptframe`, returning `None` on unsupported/mock drivers."""
    with contextlib.suppress(*SELENIUM_NAV_ERRORS, AttributeError, TypeError, ValueError):
        raw = driver.execute_script(_COMPACT_GALAXY_PROBE_JS, bool(include_hits))
        if isinstance(raw, Mapping) and raw.get("_ok") is True:
            raw_mg = raw.get("max_g")
            raw_ms = raw.get("max_s")
            mg = coerce_int(raw_mg, 0) if raw_mg is not None else 0
            ms = coerce_int(raw_ms, 0) if raw_ms is not None else 0
            hits_s = str(raw.get("hits_html") or "")
            hits_truncated = bool(raw.get("hits_truncated", False))
            if len(hits_s) > _MAX_HITS_HTML_CHARS:
                hits_s = ""
                hits_truncated = True
            return CompactGalaxyProbe(
                is_2d=bool(raw.get("is_2d", False)),
                href=str(raw.get("href") or ""),
                g=max(0, coerce_int(raw.get("g"), 0)),
                s=max(0, coerce_int(raw.get("s"), 0)),
                max_g=mg if 1 <= mg <= 50 else None,
                max_s=ms if 1 <= ms <= 1000 else None,
                origin_coords=normalize_coords(str(raw.get("origin_coords") or ""))
                or str(raw.get("origin_coords") or "").strip(),
                captcha_visible=bool(raw.get("captcha_visible", False)),
                throttled=bool(raw.get("throttled", False)),
                portal_redirect=bool(raw.get("portal_redirect", False)),
                raw_json=str(raw.get("raw_json") or "").strip(),
                hits_html=hits_s,
                has_non_2d_table=bool(raw.get("has_non_2d_table", False)),
                hits_truncated=hits_truncated,
            )
    return None


def can_use_compact_galaxy_html(probe: CompactGalaxyProbe | None, *, require_json: bool = True) -> bool:
    """Return True iff `probe` is a clean 2D Galaxy page safe to synthesize without reading `page_source`."""
    if probe is None or not probe.is_2d:
        return False
    if probe.captcha_visible or probe.throttled or probe.portal_redirect or probe.hits_truncated:
        return False
    if require_json and not (probe.raw_json.startswith("{") and '"planets"' in probe.raw_json):
        return False
    return True


def synthesize_compact_galaxy_html(probe: CompactGalaxyProbe) -> str:
    """Synthesize minimal valid HTML (~5-10 KB) compatible with `parse_galaxy_system_html` and 2D checks."""
    origin_esc = html_mod.escape(probe.origin_coords)
    safe_json = _TEXTAREA_CLOSE_RE.sub(r"<\\/textarea", probe.raw_json) if probe.raw_json else ""
    parts = [
        '<html><body><div id="galaxy-bar"></div><div id="flight-spy"></div>',
        f'<span id="planet-coords">{origin_esc}</span>',
    ]
    if probe.g > 0:
        parts.append(f'<input id="fa-gal" value="{probe.g}"/>')
    if probe.s > 0:
        parts.append(f'<input id="fa-sun" value="{probe.s}"/>')
    if probe.hits_html:
        parts.append(probe.hits_html)
    parts.append(f'<textarea id="json-element">{safe_json}</textarea></body></html>')
    return "".join(parts)


def _find_planet_row_in_json(raw_json: str, position: int) -> tuple[bool, Mapping[str, object] | None]:
    if not raw_json or not raw_json.startswith("{") or position <= 0:
        return False, None
    with contextlib.suppress(ValueError, TypeError):
        parsed = json.loads(raw_json)
        planets = parsed.get("planets") if isinstance(parsed, Mapping) else None
        if isinstance(planets, Mapping):
            row = planets.get(str(position))
            if isinstance(row, Mapping):
                return True, row
            matched = next(
                (
                    item
                    for item in planets.values()
                    if isinstance(item, Mapping) and coerce_int(item.get("position"), 0) == position
                ),
                None,
            )
            return True, matched
        if isinstance(planets, list):
            idx = position - 1
            if 0 <= idx < len(planets) and isinstance(planets[idx], Mapping):
                cand = planets[idx]
                if coerce_int(cand.get("position"), position) == position:
                    return True, cand
            matched = next(
                (
                    item
                    for item in planets
                    if isinstance(item, Mapping) and coerce_int(item.get("position"), 0) == position
                ),
                None,
            )
            return True, matched
    return False, None


def parse_slot_event_flag_from_json(raw_json: str, position: int) -> tuple[bool, bool]:
    """Return `(json_present, is_event_planet)` for `position` parsed directly from `raw_json`."""
    json_ok, row = _find_planet_row_in_json(raw_json, position)
    if not json_ok:
        return False, False
    if row is None:
        return True, False
    img = str(row.get("image") or row.get("img") or "")
    return True, bool(row.get("isEventPlanet") or row.get("is_event_planet") or _EVENT_IMG_RE.search(img))


def parse_slot_planet_id_from_json(raw_json: str, position: int) -> int | None:
    """Return positive `planet_id` for `position` parsed directly from `raw_json`, or `None`."""
    json_ok, row = _find_planet_row_in_json(raw_json, position)
    if not json_ok or row is None:
        return None
    pid = coerce_int(row.get("id"), 0)
    return int(pid) if pid > 0 else None


def parse_slot_planet_id_from_html(html: str, position: int) -> int | None:
    """Return positive `planet_id` for `position` from `#json-element` in `html`, or `None`."""
    if not html or position <= 0:
        return None
    m = _JSON_ELEMENT_BODY_RE.search(html)
    if m is None:
        return None
    raw_body = m.group(2).strip()
    pid = parse_slot_planet_id_from_json(raw_body, position)
    if pid is not None:
        return pid
    unesc = html_mod.unescape(raw_body).strip()
    return parse_slot_planet_id_from_json(unesc, position) if unesc != raw_body else None


def read_compact_or_full_galaxy_html(
    driver: WebDriverLike,
    dom: _GalaxyDomSyncProto,
    guards: _PageGuardsProto,
    *,
    include_hits: bool = False,
    require_json: bool = True,
    probe_meta: dict[str, bool] | None = None,
) -> tuple[str, CompactGalaxyProbe | None]:
    """Return compact synthesized 2D Galaxy HTML when clean, else fall back to `sync` + `page_source` + guards."""
    probe = probe_compact_galaxy_dom(driver, include_hits=include_hits)
    if (
        probe is not None
        and (probe.max_g is not None or probe.max_s is not None)
        and isinstance(dom, _HasRecordBoundsProto)
    ):
        dom.record_universe_bounds(max_galaxies=probe.max_g, max_system=probe.max_s)
    usable = can_use_compact_galaxy_html(probe, require_json=require_json) and probe is not None
    if probe_meta is not None:
        probe_meta["compact"] = usable
        probe_meta["hits_trunc"] = bool(probe is not None and probe.hits_truncated)
    if usable and probe is not None:
        return synthesize_compact_galaxy_html(probe), probe
    dom.sync_galaxy_json_textarea()
    full_html = driver.page_source or ""
    guards.check_page_guards(full_html)
    return full_html, None


def read_hauptframe_compact_or_full(driver: WebDriverLike) -> tuple[str, str]:
    """Read `(url, html)` for `F_Hauptframe`, avoiding 432 KB `page_source` when already on clean 2D Galaxy."""
    probe = probe_compact_galaxy_dom(driver, include_hits=False)
    if probe is not None:
        if can_use_compact_galaxy_html(probe, require_json=False):
            return probe.href, synthesize_compact_galaxy_html(probe)
        raw_html = driver.page_source
        return (probe.href, raw_html) if isinstance(raw_html, str) else ("", "")
    raw_url = driver.execute_script("return location.href;")
    raw_html = driver.page_source
    if not isinstance(raw_url, str) or not isinstance(raw_html, str):
        return "", ""
    return raw_url, raw_html


__all__ = [
    "CompactGalaxyProbe",
    "can_use_compact_galaxy_html",
    "parse_slot_event_flag_from_json",
    "parse_slot_planet_id_from_html",
    "parse_slot_planet_id_from_json",
    "probe_compact_galaxy_dom",
    "read_compact_or_full_galaxy_html",
    "read_hauptframe_compact_or_full",
    "synthesize_compact_galaxy_html",
]
