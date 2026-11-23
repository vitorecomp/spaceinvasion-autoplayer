"""Pure snapshot decoding, eligibility guards, and spec codecs for `alien_attack`."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
import re

from backend.core.alien_attack import AlienAttackPlan, choose_alien_attack_ships
from backend.core.alien_status import is_attack_zone_issue_text
from backend.core.model import PlannedAction
from backend.session.executor._alien_setup import format_alien_ships_spec, parse_alien_ships_spec

_AZ_POINTS_MIN = 25_000_000
_RAW_DIAG_JSON_MAX = 1500
_ATTACK_SPEC_COORDS_RE = re.compile(r"g=(\d+),s=(\d+)")


def format_alien_attack_spec(*, galaxy: int, system: int, ships: Mapping[int, int] | None = None) -> str:
    """Format canonical target string `g=2,s=380` or `g=2,s=380;s1=10` for `PlannedAction`."""
    base = f"g={int(galaxy)},s={int(system)}"
    if ships is None:
        return base
    return f"{base};{format_alien_ships_spec(ships)}"


def parse_alien_attack_spec(spec: str) -> tuple[int | None, int | None, dict[int, int] | None]:
    """Decode `(galaxy, system, explicit_ships)` from `PlannedAction.target_name`."""
    raw = (spec or "").strip()
    m = _ATTACK_SPEC_COORDS_RE.search(raw)
    galaxy = int(m.group(1)) if m else None
    system = int(m.group(2)) if m else None
    if ";" not in raw:
        return (galaxy, system, None)
    _, ship_part = raw.split(";", 1)
    if ship_part.strip() == "none":
        return (galaxy, system, {})
    return (galaxy, system, parse_alien_ships_spec(ship_part))


def coerce_int(raw: object, default: int = 0) -> int:
    if isinstance(raw, bool):
        return default
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        return int(raw)
    if isinstance(raw, str):
        s = raw.strip()
        if s.lstrip("-").isdigit():
            return int(s)
    return default


def _coerce_float(raw: object, default: float = 0.0) -> float:
    if isinstance(raw, bool):
        return default
    if isinstance(raw, (int, float)):
        return float(raw)
    if isinstance(raw, str):
        try:
            return float(raw.strip())
        except ValueError:
            return default
    return default


def _extract_required_ships(hole: Mapping[str, object]) -> dict[int, int]:
    t_obj = hole.get("t")
    if not isinstance(t_obj, Mapping):
        return {}
    raw_s = t_obj.get("s")
    if not isinstance(raw_s, Mapping):
        return {}
    out: dict[int, int] = {}
    for k, v in raw_s.items():
        if isinstance(k, bool):
            continue
        k_s = str(k).strip().lstrip("s")
        if not (k_s.isascii() and k_s.isdigit()):
            continue
        amt = coerce_int(v.get("a") if isinstance(v, Mapping) else v, 0)
        if amt > 0:
            out[int(k_s)] = amt
    return out


def _extract_ha_left(hole: Mapping[str, object], my: Mapping[str, object]) -> int:
    alien_obj = my.get("alien")
    if isinstance(alien_obj, Mapping):
        ha_obj = alien_obj.get("ha")
        if isinstance(ha_obj, Mapping) and "l" in ha_obj:
            return max(0, coerce_int(ha_obj.get("l"), 0))
    hole_ha = hole.get("ha")
    if isinstance(hole_ha, Mapping) and "l" in hole_ha:
        return max(0, coerce_int(hole_ha.get("l"), 0))
    return 0


def _extract_remaining_plan_ships(my: Mapping[str, object], hole: Mapping[str, object]) -> dict[int, int]:
    ships_obj = my.get("ships")
    raw_plan = ships_obj.get("plan") if isinstance(ships_obj, Mapping) else None
    if not isinstance(raw_plan, Mapping):
        raw_plan = hole.get("ms") if isinstance(hole.get("ms"), Mapping) else {}
    out: dict[int, int] = {}
    if isinstance(raw_plan, Mapping):
        for k, v in raw_plan.items():
            k_s = str(k).strip().lstrip("s")
            if k_s.isascii() and k_s.isdigit():
                out[int(k_s)] = max(0, coerce_int(v, 0))
    return out


def _extract_expected_rewards(hole: Mapping[str, object]) -> dict[str, object]:
    r_obj = hole.get("r")
    if not isinstance(r_obj, Mapping):
        return {"spice": 0, "emblems": 0, "other": {}}
    other_raw = r_obj.get("o")
    other = {str(k): coerce_int(v, 0) for k, v in other_raw.items()} if isinstance(other_raw, Mapping) else {}
    return {
        "spice": max(0, coerce_int(r_obj.get("s"), 0)),
        "emblems": max(0, coerce_int(r_obj.get("e"), 0)),
        "other": other,
    }


def _validate_hole_eligibility(
    *,
    hole: Mapping[str, object],
    my: Mapping[str, object],
    issue: object,
    plan: AlienAttackPlan,
    want_galaxy: int,
    want_system: int,
) -> tuple[str | None, int, bool]:
    hole_id = coerce_int(hole.get("id"), 0)
    raw_lvl = coerce_int(hole.get("l"), -1) if "l" in hole else -1
    level: int | None = raw_lvl if raw_lvl >= 0 else None
    hole_g = coerce_int(hole.get("g"), want_galaxy)
    hole_s = coerce_int(hole.get("s"), want_system)
    att_raw = hole.get("att")
    att = bool(att_raw) and str(att_raw).strip().lower() not in ("false", "0", "")
    al = coerce_int(hole.get("al"), 0)
    points = coerce_int(my.get("points"), 0)

    if hole_g != want_galaxy or hole_s != want_system:
        return (
            f"Refused: loaded Black Hole coords {hole_g}:{hole_s} do not match requested {want_galaxy}:{want_system}.",
            hole_id,
            att,
        )
    if issue is not True:
        lvl_txt = str(level) if level is not None else "unknown"
        if is_attack_zone_issue_text(issue) and points < _AZ_POINTS_MIN:
            return (
                f"Refused: si.getBlackHoleIssue() returned {issue!r} "
                f"(hole.l={lvl_txt}; account has {points}, requires >= {_AZ_POINTS_MIN} points for higher attack zones).",
                hole_id,
                att,
            )
        return (
            f"Refused: si.getBlackHoleIssue() returned {issue!r} (hole.l={lvl_txt}, must be True).",
            hole_id,
            att,
        )
    if att:
        return ("Refused: Black Hole already has an active attack (hole.att is set).", hole_id, att)
    if al <= 0:
        return ("Refused: no remaining Black Hole wave attacks left (hole.al <= 0).", hole_id, att)
    if plan.error is not None:
        return (plan.error, hole_id, att)
    return (None, hole_id, att)


def evaluate_hole_snapshot(
    act: PlannedAction,
    snap: Mapping[str, object],
    *,
    want_g: int,
    want_s: int,
    chosen_explicit: Mapping[int, int] | None,
) -> tuple[str | None, int, bool, AlienAttackPlan, PlannedAction, dict[str, object]]:
    """Plan attack ships and validate black hole eligibility from a `si` snapshot."""
    hole_raw = snap.get("hole")
    hole: Mapping[str, object] = hole_raw if isinstance(hole_raw, Mapping) else {}
    my_raw = snap.get("my")
    my: Mapping[str, object] = my_raw if isinstance(my_raw, Mapping) else {}
    shipdata_raw = snap.get("shipdata")
    shipdata: Mapping[str, object] = shipdata_raw if isinstance(shipdata_raw, Mapping) else {}
    issue: object = snap.get("issue")
    req_ships = _extract_required_ships(hole)
    t_obj = hole.get("t") if isinstance(hole.get("t"), Mapping) else {}
    req_power = _coerce_float(t_obj.get("p") if isinstance(t_obj, Mapping) else 0, 0.0)
    rewards = _extract_expected_rewards(hole)
    remaining = _extract_remaining_plan_ships(my, hole)
    want_hidden = _extract_ha_left(hole, my) > 0

    plan = choose_alien_attack_ships(
        remaining_ships=remaining,
        shipdata=shipdata,
        required_power=req_power,
        required_ships=req_ships,
        reward_spice=int(rewards["spice"]) if isinstance(rewards["spice"], int) else 0,
        explicit_ships=chosen_explicit,
    )
    err, hole_id, att_before = _validate_hole_eligibility(
        hole=hole, my=my, issue=issue, plan=plan, want_galaxy=want_g, want_system=want_s
    )
    enriched_act = replace(
        act,
        target_id=hole_id if hole_id > 0 else act.target_id,
        target_name=format_alien_attack_spec(galaxy=want_g, system=want_s, ships=plan.ships or chosen_explicit),
    )
    raw_lvl = coerce_int(hole.get("l"), -1) if "l" in hole else -1
    hole_level: int | None = raw_lvl if raw_lvl >= 0 else None
    details: dict[str, object] = {
        "origin_planet_id": act.planet_id,
        "origin_coords": act.planet_coords,
        "galaxy": want_g,
        "system": want_s,
        "hole_level": hole_level,
        "hole": dict(hole),
        "my": dict(my),
        "issue": issue,
        "planned_ships": {str(sid): cnt for sid, cnt in sorted(plan.ships.items())},
        "planned_power": plan.total_power,
        "planned_capacity": plan.total_capacity,
        "expected_rewards": rewards,
        "invisible_attack": want_hidden,
        "last_alien_flight_error": None,
        "att": att_before,
    }
    return (err, hole_id, want_hidden, plan, enriched_act, details)


READ_PLAN_STATE_JS = """
if (typeof si === 'undefined' || !si) { return null; }
return {
  planShips: si.planShips || null,
  planHiddenFlight: Boolean(si.planHiddenFlight)
};
"""

POLL_FLIGHT_OUTCOME_JS = """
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

READ_HOLE_STATE_JS = """
var wantG = Number(arguments[0]), wantS = Number(arguments[1]);
if (typeof si === 'undefined' || !si) { return null; }
var resObj = si.result;
var resType = typeof resObj;
var hasResult = Boolean(resObj && resType === 'object');
var rp = (hasResult && resObj.position && typeof resObj.position === 'object') ? resObj.position : null;
var hasPosition = Boolean(rp);
var resG = rp ? Number(rp.galaxy || 0) : 0;
var resS = rp ? Number((rp.system != null ? rp.system : rp.sun) || 0) : 0;
var siG = (si.galaxy != null && !isNaN(Number(si.galaxy))) ? Number(si.galaxy) : null;
var siS = (si.sun != null && !isNaN(Number(si.sun))) ? Number(si.sun) : null;
var hasStartTime = (typeof si.startTime === 'number' && !isNaN(si.startTime));
var hc = document.getElementById('hole-container');
var hcDisp = false;
if (hc) {
  var st = window.getComputedStyle ? window.getComputedStyle(hc) : hc.style;
  var disp = st ? String(st.display || '').toLowerCase() : '';
  hcDisp = (disp !== '' && disp !== 'none');
}
var resKeys = hasResult ? Object.keys(resObj) : [];
function capJson(val) {
  if (typeof val === 'undefined') return 'undefined';
  try { var s = JSON.stringify(val); return (typeof s === 'string') ? s.slice(0, 1500) : String(s); }
  catch (e) { return 'stringify_error:' + e; }
}
var sysMatches = (siG === wantG && siS === wantS) && hasPosition && (resG === wantG && resS === wantS);
var ready = Boolean(hasResult && hasPosition && hasStartTime && !si._getStatus && sysMatches && (typeof si.hole !== 'undefined'));
return {
  ready: ready,
  hasResult: hasResult,
  hasPosition: hasPosition,
  hasStartTime: hasStartTime,
  resultType: resType,
  resultKeys: resKeys,
  holeType: typeof si.hole,
  siHoleJson: capJson(si.hole),
  resultHoleJson: hasResult ? capJson(resObj.hole) : 'no_result',
  siGalaxy: siG,
  siSun: siS,
  resultGalaxy: resG || null,
  resultSun: resS || null,
  holeContainerDisplayed: hcDisp,
  hasHole: Boolean(si.hole && si.hole !== false),
  hole: (si.hole && typeof si.hole === 'object') ? si.hole : null,
  my: (hasResult && resObj.my) ? resObj.my : null,
  shipdata: si.shipdata || null,
  issue: (typeof si.getBlackHoleIssue === 'function') ? si.getBlackHoleIssue() : null
};
"""


def _cap_diag_str(raw: object) -> str | None:
    if raw is None:
        return None
    return str(raw)[:_RAW_DIAG_JSON_MAX]


def hole_snapshot_is_ready(snap: object, *, want_g: int, want_s: int) -> bool:
    """Return True once `si.result.position` and `si.startTime` reflect `(want_g, want_s)`."""
    if not isinstance(snap, Mapping):
        return False
    if "ready" in snap:
        if not bool(snap.get("ready")):
            return False
        if not bool(snap.get("hasResult", False)) or not bool(snap.get("hasPosition", False)):
            return False
        if not bool(snap.get("hasStartTime", False)):
            return False
        if coerce_int(snap.get("resultGalaxy"), 0) != int(want_g) or coerce_int(snap.get("resultSun"), 0) != int(
            want_s
        ):
            return False
        si_g = snap.get("siGalaxy")
        si_s = snap.get("siSun")
        if si_g is None or coerce_int(si_g, 0) != int(want_g):
            return False
        return si_s is not None and coerce_int(si_s, 0) == int(want_s)
    return bool(snap.get("hasHole") and isinstance(snap.get("hole"), Mapping))


def build_missing_hole_diagnostics(
    snap: object,
    *,
    act: PlannedAction,
    want_g: int,
    want_s: int,
    polls: int,
) -> tuple[str, dict[str, object]]:
    """Format diagnostic message and raw `si` inspection facts when `si.hole` is absent."""
    m = snap if isinstance(snap, Mapping) else {}
    si_g = m.get("siGalaxy")
    si_s = m.get("siSun")
    res_type = str(m.get("resultType") or ("null" if snap is None else type(snap).__name__))
    hc_disp = bool(m.get("holeContainerDisplayed", False))
    raw_keys = m.get("resultKeys")
    result_keys = [str(k) for k in raw_keys] if isinstance(raw_keys, list) else []
    hole_type = str(m.get("holeType")) if m.get("holeType") is not None else None
    si_hole_json = _cap_diag_str(m.get("siHoleJson"))
    result_hole_json = _cap_diag_str(m.get("resultHoleJson"))
    details: dict[str, object] = {
        "origin_planet_id": act.planet_id,
        "origin_coords": act.planet_coords,
        "galaxy": want_g,
        "system": want_s,
        "si_galaxy": si_g,
        "si_sun": si_s,
        "result_type": res_type,
        "has_result": bool(m.get("hasResult", False)),
        "has_position": bool(m.get("hasPosition", False)),
        "has_start_time": bool(m.get("hasStartTime", False)),
        "result_galaxy": m.get("resultGalaxy"),
        "result_sun": m.get("resultSun"),
        "result_keys": result_keys,
        "hole_type": hole_type,
        "si_hole_json": si_hole_json,
        "result_hole_json": result_hole_json,
        "hole_container_displayed": hc_disp,
        "polls": int(polls),
    }
    msg = (
        f"No Black Hole found at galaxy {want_g} system {want_s} "
        f"(si.galaxy={si_g!r}, si.sun={si_s!r}, typeof si.result={res_type!r}, "
        f"has_position={details['has_position']}, has_start_time={details['has_start_time']}, "
        f"hole_type={hole_type!r}, result_keys={result_keys!r}, #hole-container displayed={hc_disp})."
    )
    return (msg, details)


__all__ = [
    "POLL_FLIGHT_OUTCOME_JS",
    "READ_HOLE_STATE_JS",
    "READ_PLAN_STATE_JS",
    "build_missing_hole_diagnostics",
    "coerce_int",
    "evaluate_hole_snapshot",
    "format_alien_attack_spec",
    "hole_snapshot_is_ready",
    "parse_alien_attack_spec",
]
