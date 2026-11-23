"""JavaScript Selenium probes for SpaceInvasion `internalGalaxy` Black Hole state (`si.*`)."""

from __future__ import annotations

from typing import Final

_JS_PLAIN_HELPER: Final[str] = (
    "function plain(o, d) {"
    " if (o === null || typeof o !== 'object' || d > 8) return o;"
    " var out = {};"
    " for (var k in o) { if (Object.prototype.hasOwnProperty.call(o, k)) out[k] = plain(o[k], d + 1); }"
    " return out; }"
)

READ_PLAN_STATE_JS: Final[str] = (
    f"if (typeof si === 'undefined' || !si) {{ return null; }}\n{_JS_PLAIN_HELPER}\n"
    "var ps = (si.planShips !== null && typeof si.planShips === 'object') ? plain(si.planShips, 0) : null;\n"
    "return { planShips: ps, planHiddenFlight: Boolean(si.planHiddenFlight) };"
)

POLL_FLIGHT_OUTCOME_JS: Final[str] = """
if (typeof si === 'undefined' || !si) { return null; }
var blk = document.getElementById("blackhole-attack");
var visible = Boolean(blk && blk.innerHTML !== "" && (!blk.style || blk.style.display !== "none"));
return {
  err: (si.lastAlienFlightError !== false && si.lastAlienFlightError != null) ? String(si.lastAlienFlightError) : "",
  att: (si.hole && si.hole.att) ? si.hole.att : false,
  playerPlanAttack: Boolean(si.playerPlanAttack),
  planVisible: visible,
  loading: Boolean(si.isLoading || si.loading)
};
"""

READ_HOLE_STATE_JS: Final[str] = (
    "var wantG = Number(arguments[0]), wantS = Number(arguments[1]);\n"
    "if (typeof si === 'undefined' || !si) { return null; }\n"
    f"{_JS_PLAIN_HELPER}\n"
    "var resObj = si.result, resType = typeof resObj, hasResult = Boolean(resObj && resType === 'object');\n"
    "var rp = (hasResult && resObj.position && typeof resObj.position === 'object') ? resObj.position : null;\n"
    "var hasPosition = Boolean(rp);\n"
    "var resG = rp ? Number(rp.galaxy || 0) : 0, resS = rp ? Number((rp.system != null ? rp.system : rp.sun) || 0) : 0;\n"
    "var siG = (si.galaxy != null && !isNaN(Number(si.galaxy))) ? Number(si.galaxy) : null;\n"
    "var siS = (si.sun != null && !isNaN(Number(si.sun))) ? Number(si.sun) : null;\n"
    "var hasStartTime = (typeof si.startTime === 'number' && !isNaN(si.startTime));\n"
    "var hc = document.getElementById('hole-container'), hcDisp = false;\n"
    "if (hc) {\n"
    "  var st = window.getComputedStyle ? window.getComputedStyle(hc) : hc.style;\n"
    "  var disp = st ? String(st.display || '').toLowerCase() : '';\n"
    "  hcDisp = (disp !== '' && disp !== 'none');\n"
    "}\n"
    "var resKeys = hasResult ? Object.keys(resObj) : [];\n"
    "function capJson(val) {\n"
    "  if (typeof val === 'undefined') return 'undefined';\n"
    "  try {\n"
    "    var norm = (val !== null && typeof val === 'object') ? plain(val, 0) : val;\n"
    "    var s = JSON.stringify(norm); return (typeof s === 'string') ? s.slice(0, 1500) : String(s);\n"
    "  } catch (e) { return 'stringify_error:' + e; }\n"
    "}\n"
    "var rawHole = si.hole;\n"
    "var holeObj = (rawHole !== false && rawHole !== null && typeof rawHole === 'object') ? plain(rawHole, 0) : null;\n"
    "var holeKeys = holeObj ? Object.keys(holeObj).sort() : [];\n"
    "var hasHole = Boolean(holeObj && holeKeys.length > 0);\n"
    "if (!hasHole) { holeObj = null; }\n"
    "var sysMatches = (siG === wantG && siS === wantS) && hasPosition && (resG === wantG && resS === wantS);\n"
    "var ready = Boolean(hasResult && hasPosition && hasStartTime && !si._getStatus && sysMatches && (typeof si.hole !== 'undefined'));\n"
    "return {\n"
    "  ready: ready, hasResult: hasResult, hasPosition: hasPosition, hasStartTime: hasStartTime,\n"
    "  resultType: resType, resultKeys: resKeys, holeType: typeof si.hole, holeKeys: holeKeys,\n"
    "  siHoleJson: capJson(si.hole), resultHoleJson: hasResult ? capJson(resObj.hole) : 'no_result',\n"
    "  siGalaxy: siG, siSun: siS, resultGalaxy: resG || null, resultSun: resS || null,\n"
    "  holeContainerDisplayed: hcDisp, hasHole: hasHole, hole: holeObj,\n"
    "  my: (hasResult && resObj.my && typeof resObj.my === 'object') ? plain(resObj.my, 0) : null,\n"
    "  shipdata: (si.shipdata && typeof si.shipdata === 'object') ? plain(si.shipdata, 0) : null,\n"
    "  issue: (typeof si.getBlackHoleIssue === 'function') ? si.getBlackHoleIssue() : null\n"
    "};"
)

__all__ = [
    "POLL_FLIGHT_OUTCOME_JS",
    "READ_HOLE_STATE_JS",
    "READ_PLAN_STATE_JS",
]
