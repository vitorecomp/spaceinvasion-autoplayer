"""Pure Alien Wave persistent status schema, normalization, mutations, and plan_eval summary."""

from __future__ import annotations

from collections.abc import Mapping
import copy
import math
import time

from backend.core.catalog import SHIP_SLUG_BY_KEY, SHIPS

ALIEN_STATUS_META_KEY: str = "alien_status"
ALIEN_SCAN_INTERVAL_SECONDS: int = 6 * 3600
ALIEN_HOLE_BLOCK_SECONDS: int = 6 * 3600
ALIEN_PROBE_WINDOW_SECONDS: int = 24 * 3600
_AZ_ISSUE_TOKENS: tuple[str, ...] = (
    "incorrect attack zone",
    "attack zone",
    "zone mismatch",
    "angriffszone",
)


def _coerce_opt_int(raw: object) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        return int(raw) if math.isfinite(raw) else None
    if isinstance(raw, str):
        s = raw.strip()
        if s.lstrip("-").isdigit():
            return int(s)
    return None


def _coerce_int(raw: object, default: int = 0) -> int:
    val = _coerce_opt_int(raw)
    return default if val is None else val


def _coerce_float(raw: object, default: float = 0.0) -> float:
    if isinstance(raw, bool):
        return default
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) else default
    if isinstance(raw, str):
        try:
            val = float(raw.strip())
            return val if math.isfinite(val) else default
        except ValueError:
            return default
    return default


def _coerce_opt_bool(raw: object) -> bool | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    if isinstance(raw, str):
        s = raw.strip().lower()
        if s in ("true", "1", "yes", "on"):
            return True
        if s in ("false", "0", "no", "off"):
            return False
    return None


def _resolve_ship_id_by_name(raw_name: object) -> int:
    name_low = str(raw_name or "").strip().lower()
    if not name_low:
        return 0
    for key, slug in SHIP_SLUG_BY_KEY.items():
        if not (key.startswith("s") and key[1:].isdigit()):
            continue
        entry = SHIPS.get(slug)
        if isinstance(entry, Mapping):
            cname = str(entry.get("name") or "").strip().lower()
            if cname == name_low or slug.lower() == name_low:
                return int(key[1:])
    return 0


def _norm_ship_id_str(raw: object) -> str | None:
    if isinstance(raw, bool):
        return None
    s = str(raw).strip().lstrip("sS")
    if s.isascii() and s.isdigit() and int(s) > 0:
        return str(int(s))
    return None


def normalize_hole_block_key(galaxy: int, system: int) -> str:
    """Canonical block key `'G:S'` used in `alien_status['hole_blocks']`."""
    return f"{int(galaxy)}:{int(system)}"


def default_alien_status() -> dict[str, object]:
    """Return a clean empty `alien_status` document."""
    return {
        "window": "",
        "time_left": "",
        "time_left_seconds": None,
        "wave_active": False,
        "fleet_assembled": False,
        "strength_start": None,
        "strength_current": None,
        "attacks_used": None,
        "attacks_max": None,
        "emblems_looted": None,
        "emblems_max": None,
        "spice_looted": None,
        "spice_limit": None,
        "remaining_ships": {},
        "assembled_ships": [],
        "holes": [],
        "hole_blocks": {},
        "blocked_classes": {},
        "class_verdicts": {},
        "probe_timestamps": [],
        "no_attackable_notified_window": "",
        "last_scan_ts": 0.0,
        "last_navi_check_ts": 0.0,
        "navi_has_alien": None,
    }


def _norm_remaining_ships(raw: object) -> dict[str, int]:
    out: dict[str, int] = {}
    if not isinstance(raw, Mapping):
        return out
    for raw_k, raw_v in raw.items():
        sid_str = _norm_ship_id_str(raw_k)
        if sid_str is None:
            continue
        out[sid_str] = max(0, _coerce_int(raw_v, 0))
    return dict(sorted(out.items(), key=lambda kv: int(kv[0])))


def _norm_assembled_ships(raw: object) -> list[dict[str, object]]:
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[dict[str, object]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        sid = max(0, _coerce_int(item.get("ship_id"), 0))
        name = str(item.get("name") or "").strip()
        if sid <= 0 and name:
            sid = _resolve_ship_id_by_name(name)
        remaining = max(0, _coerce_int(item.get("remaining"), 0))
        start = max(0, _coerce_int(item.get("start"), 0))
        out.append({"ship_id": sid, "name": name, "remaining": remaining, "start": start})
    return out


def _norm_holes(raw: object) -> list[dict[str, object]]:
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[dict[str, object]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        galaxy = max(0, _coerce_int(item.get("galaxy"), 0))
        system = max(0, _coerce_int(item.get("system"), 0))
        if galaxy <= 0 or system <= 0:
            continue
        req_ships_raw = item.get("required_ships")
        req_ships = (
            {str(k): max(0, _coerce_int(v, 0)) for k, v in req_ships_raw.items() if str(k).strip()}
            if isinstance(req_ships_raw, Mapping)
            else {}
        )
        req_ids_raw = item.get("required_ship_ids")
        req_ids: dict[str, int] = {}
        if isinstance(req_ids_raw, Mapping):
            for rk, rv in req_ids_raw.items():
                sid_s = _norm_ship_id_str(rk)
                cnt = max(0, _coerce_int(rv, 0))
                if sid_s is not None and cnt > 0:
                    req_ids[sid_s] = cnt
        other_raw = item.get("other_rewards")
        other = (
            {str(k): max(0, _coerce_int(v, 0)) for k, v in other_raw.items() if str(k).strip()}
            if isinstance(other_raw, Mapping)
            else {}
        )
        lvl_opt = _coerce_opt_int(item.get("level_class"))
        out.append(
            {
                "hole_id": max(0, _coerce_int(item.get("hole_id"), 0)),
                "galaxy": galaxy,
                "system": system,
                "level_class": lvl_opt,
                "required_power": max(0, _coerce_int(item.get("required_power"), 0)),
                "required_ships": req_ships,
                "required_ship_ids": dict(sorted(req_ids.items(), key=lambda kv: int(kv[0]))),
                "reward_spice": max(0, _coerce_int(item.get("reward_spice"), 0)),
                "reward_emblems": max(0, _coerce_int(item.get("reward_emblems"), 0)),
                "other_rewards": other,
                "attacked": bool(item.get("attacked", False)),
            }
        )
    return out


def _norm_hole_blocks(raw: object, *, now_ts: float | None = None) -> dict[str, float]:
    out: dict[str, float] = {}
    if not isinstance(raw, Mapping):
        return out
    for raw_k, raw_v in raw.items():
        key = str(raw_k).strip()
        parts = key.split(":", 1)
        if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()):
            continue
        g, s = int(parts[0]), int(parts[1])
        if g <= 0 or s <= 0:
            continue
        until_ts = _coerce_float(raw_v, 0.0)
        if until_ts <= 0.0:
            continue
        if now_ts is not None and until_ts <= float(now_ts):
            continue
        out[normalize_hole_block_key(g, s)] = round(until_ts, 3)
    return dict(sorted(out.items()))


def _norm_blocked_classes(raw: object, *, now_ts: float | None = None) -> dict[str, float]:
    out: dict[str, float] = {}
    if not isinstance(raw, Mapping):
        return out
    for raw_k, raw_v in raw.items():
        cls_int = _coerce_opt_int(raw_k)
        if cls_int is None or cls_int < 0:
            continue
        until_ts = _coerce_float(raw_v, 0.0)
        if until_ts <= 0.0:
            continue
        if now_ts is not None and until_ts <= float(now_ts):
            continue
        out[str(cls_int)] = round(until_ts, 3)
    return dict(sorted(out.items(), key=lambda kv: int(kv[0])))


def is_attack_zone_issue_text(raw_issue: object) -> bool:
    """Return True when `si.getBlackHoleIssue()` text indicates an attack-zone mismatch."""
    if not isinstance(raw_issue, str):
        return False
    low = raw_issue.strip().lower()
    return bool(low) and any(tok in low for tok in _AZ_ISSUE_TOKENS)


def blocked_class_is_active(
    blocked_classes: Mapping[str, object] | None,
    level_class: int | None,
    *,
    now_ts: float | None = None,
) -> bool:
    """Return True when scanner `level_class` is currently AZ-blocked."""
    if level_class is None or not isinstance(blocked_classes, Mapping):
        return False
    until = _coerce_float(blocked_classes.get(str(int(level_class))), 0.0)
    return until > 0.0 and (now_ts is None or until > float(now_ts))


def compute_wave_end_ts(status: Mapping[str, object] | None, *, now_ts: float | None = None) -> float:
    """Estimate wave end epoch seconds from persisted `last_scan_ts` + `time_left_seconds`."""
    now = time.time() if now_ts is None else float(now_ts)
    if not isinstance(status, Mapping):
        return now + float(7 * 86400)
    tl_sec = _coerce_opt_int(status.get("time_left_seconds"))
    if tl_sec is None or tl_sec <= 0:
        return now + float(7 * 86400)
    last_scan_ts = max(0.0, _coerce_float(status.get("last_scan_ts"), 0.0))
    base = last_scan_ts if last_scan_ts > 0.0 else now
    return max(now + 60.0, base + float(tl_sec))


def _norm_class_verdicts(raw: object) -> dict[str, dict[str, object]]:
    out: dict[str, dict[str, object]] = {}
    if not isinstance(raw, Mapping):
        return out
    for raw_k, raw_v in raw.items():
        cls_int = _coerce_opt_int(raw_k)
        if cls_int is None or cls_int < 0 or not isinstance(raw_v, Mapping):
            continue
        verdict = str(raw_v.get("verdict") or "").strip().lower()
        if verdict not in ("ok", "blocked_zone", "blocked_other"):
            continue
        raw_issue = raw_v.get("issue")
        clean_issue: object = (
            raw_issue if isinstance(raw_issue, bool) else (str(raw_issue).strip() if raw_issue is not None else None)
        )
        hl_opt = _coerce_opt_int(raw_v.get("hole_level"))
        ts_val = max(0.0, _coerce_float(raw_v.get("ts"), 0.0))
        out[str(cls_int)] = {
            "verdict": verdict,
            "issue": clean_issue,
            "hole_level": hl_opt,
            "ts": round(ts_val, 3),
        }
    return dict(sorted(out.items(), key=lambda kv: int(kv[0])))


def _norm_probe_timestamps(raw: object, *, now_ts: float | None = None) -> list[float]:
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[float] = []
    for item in raw:
        ts_val = _coerce_float(item, 0.0)
        if ts_val <= 0.0:
            continue
        if now_ts is not None and (float(now_ts) - ts_val) >= float(ALIEN_PROBE_WINDOW_SECONDS):
            continue
        out.append(round(ts_val, 3))
    out.sort()
    return out


def normalize_alien_status(raw: object, *, now_ts: float | None = None) -> dict[str, object]:
    """Validate and coerce an arbitrary mapping into the canonical `alien_status` shape."""
    base = default_alien_status()
    if not isinstance(raw, Mapping):
        return base
    tl_sec = _coerce_opt_int(raw.get("time_left_seconds"))
    base.update(
        {
            "window": str(raw.get("window") or raw.get("wave_window") or "").strip(),
            "time_left": str(raw.get("time_left") or "").strip(),
            "time_left_seconds": max(0, tl_sec) if tl_sec is not None else None,
            "wave_active": bool(raw.get("wave_active", False)),
            "fleet_assembled": bool(raw.get("fleet_assembled", False)),
            "strength_start": _coerce_opt_int(
                raw.get("strength_start") if "strength_start" in raw else raw.get("start_fleet_strength")
            ),
            "strength_current": _coerce_opt_int(
                raw.get("strength_current") if "strength_current" in raw else raw.get("current_fleet_strength")
            ),
            "attacks_used": _coerce_opt_int(raw.get("attacks_used")),
            "attacks_max": _coerce_opt_int(raw.get("attacks_max")),
            "emblems_looted": _coerce_opt_int(raw.get("emblems_looted")),
            "emblems_max": _coerce_opt_int(raw.get("emblems_max")),
            "spice_looted": _coerce_opt_int(raw.get("spice_looted")),
            "spice_limit": _coerce_opt_int(raw.get("spice_limit")),
            "remaining_ships": _norm_remaining_ships(raw.get("remaining_ships")),
            "assembled_ships": _norm_assembled_ships(raw.get("assembled_ships")),
            "holes": _norm_holes(raw.get("holes")),
            "hole_blocks": _norm_hole_blocks(raw.get("hole_blocks"), now_ts=now_ts),
            "blocked_classes": _norm_blocked_classes(raw.get("blocked_classes"), now_ts=now_ts),
            "class_verdicts": _norm_class_verdicts(raw.get("class_verdicts")),
            "probe_timestamps": _norm_probe_timestamps(raw.get("probe_timestamps"), now_ts=now_ts),
            "no_attackable_notified_window": str(raw.get("no_attackable_notified_window") or "").strip(),
            "last_scan_ts": max(0.0, _coerce_float(raw.get("last_scan_ts"), 0.0)),
            "last_navi_check_ts": max(0.0, _coerce_float(raw.get("last_navi_check_ts"), 0.0)),
            "navi_has_alien": _coerce_opt_bool(raw.get("navi_has_alien")),
        }
    )
    return base


def clone_alien_status(raw: object, *, now_ts: float | None = None) -> dict[str, object]:
    """Return a deep-copied normalized `alien_status` dictionary."""
    return copy.deepcopy(normalize_alien_status(raw, now_ts=now_ts))


def is_wave_window_active(status: Mapping[str, object] | None, *, now_ts: float | None = None) -> bool:
    """Return True when the persisted Alien Wave window is currently active."""
    if not isinstance(status, Mapping):
        return False
    if not bool(status.get("wave_active", False)):
        return False
    tl_sec = _coerce_opt_int(status.get("time_left_seconds"))
    if tl_sec is not None:
        if tl_sec <= 0:
            return False
        last_scan_ts = max(0.0, _coerce_float(status.get("last_scan_ts"), 0.0))
        if now_ts is not None and last_scan_ts > 0.0 and float(now_ts) >= (last_scan_ts + float(tl_sec)):
            return False
    return True


def _remaining_ships_from_alien_dict(alien: Mapping[str, object]) -> dict[str, int]:
    rows = _norm_assembled_ships(alien.get("assembled_ships"))
    out: dict[str, int] = {}
    for row in rows:
        sid = _coerce_int(row.get("ship_id"), 0)
        if sid > 0:
            out[str(sid)] = max(0, _coerce_int(row.get("remaining"), 0))
    return dict(sorted(out.items(), key=lambda kv: int(kv[0])))


def _wave_active_from_alien_dict(alien: Mapping[str, object]) -> bool:
    tl_sec = _coerce_opt_int(alien.get("time_left_seconds"))
    if tl_sec is not None:
        return tl_sec > 0
    window = str(alien.get("wave_window") or alien.get("window") or "").strip()
    return bool(window) or bool(alien.get("fleet_assembled", False))


def _pick_opt_int(val: object, prev_val: object, same_wave: bool) -> int | None:
    parsed = _coerce_opt_int(val)
    if parsed is not None:
        return parsed
    return _coerce_opt_int(prev_val) if same_wave else None


def alien_status_from_scan_result(
    scan_result: Mapping[str, object],
    *,
    prev_status: Mapping[str, object] | None = None,
    scanned_at_ts: float | None = None,
    navi_has_alien: bool | None = None,
) -> dict[str, object]:
    """Build updated `alien_status` from `execute_alien_scan_impl(...)` preserving prior values on partial reads."""
    now = time.time() if scanned_at_ts is None else float(scanned_at_ts)
    prev = normalize_alien_status(prev_status, now_ts=now)
    raw_alien = scan_result.get("alien")
    alien = raw_alien if isinstance(raw_alien, Mapping) else {}
    partial_alien = bool(scan_result.get("alien_partial", False)) or not bool(alien)
    prev_window = str(prev.get("window") or "").strip()
    raw_window = str(alien.get("wave_window") or alien.get("window") or "").strip()
    raw_tl = str(alien.get("time_left") or "").strip()
    raw_tl_sec = _coerce_opt_int(alien.get("time_left_seconds"))
    wave_expired = raw_tl_sec is not None and raw_tl_sec <= 0
    same_wave = (not wave_expired) and (not prev_window or not raw_window or prev_window == raw_window)

    next_window = raw_window or (prev_window if same_wave else "")
    next_tl = raw_tl or (str(prev.get("time_left") or "") if same_wave else "")
    next_tl_sec = _pick_opt_int(alien.get("time_left_seconds"), prev.get("time_left_seconds"), same_wave)

    assembled_in = bool(alien.get("fleet_assembled", False))
    unassembled_explicit = bool(alien.get("unassembled_explicit", False))
    has_ship_table = isinstance(alien.get("ships"), list) and bool(alien.get("ships"))
    if not same_wave:
        next_assembled = assembled_in
    elif partial_alien:
        next_assembled = bool(prev.get("fleet_assembled", False))
    elif assembled_in:
        next_assembled = True
    elif unassembled_explicit or has_ship_table:
        next_assembled = False
    else:
        next_assembled = bool(prev.get("fleet_assembled", False))

    next_active = (
        False
        if wave_expired
        else (
            True
            if (raw_window or next_assembled or unassembled_explicit or has_ship_table)
            else (bool(prev.get("wave_active", False)) if same_wave else False)
        )
    )
    assm_rows = _norm_assembled_ships(alien.get("assembled_ships")) if assembled_in else []
    remaining = _remaining_ships_from_alien_dict(alien) if assembled_in else {}
    if same_wave and not assm_rows and not (not partial_alien and unassembled_explicit and not assembled_in):
        prev_assm = prev.get("assembled_ships")
        assm_rows = list(prev_assm) if isinstance(prev_assm, list) else []
        prev_rem = prev.get("remaining_ships")
        remaining = dict(prev_rem) if isinstance(prev_rem, Mapping) else {}

    cur_strength = _coerce_opt_int(alien.get("current_fleet_strength"))
    cur_str_text = alien.get("current_fleet_strength_text")
    has_cur_str = cur_strength is not None and (
        cur_strength > 0
        or (isinstance(cur_str_text, str) and bool(cur_str_text.strip()) and next_assembled)
        or (unassembled_explicit and not next_assembled)
    )
    next_cur_str = cur_strength if has_cur_str else (prev.get("strength_current") if same_wave else cur_strength)

    holes_partial = bool(scan_result.get("holes_partial", False)) or ("holes" not in scan_result)
    next_holes = (
        prev.get("holes", [])
        if (holes_partial and same_wave and bool(prev.get("holes")))
        else _norm_holes(scan_result.get("holes"))
    )
    keep_wave_state = same_wave and next_active
    return normalize_alien_status(
        {
            "window": next_window,
            "time_left": next_tl,
            "time_left_seconds": next_tl_sec,
            "wave_active": next_active,
            "fleet_assembled": next_assembled,
            "strength_start": _pick_opt_int(alien.get("start_fleet_strength"), prev.get("strength_start"), same_wave),
            "strength_current": next_cur_str,
            "attacks_used": _pick_opt_int(alien.get("attacks_used"), prev.get("attacks_used"), same_wave),
            "attacks_max": _pick_opt_int(alien.get("attacks_max"), prev.get("attacks_max"), same_wave),
            "emblems_looted": _pick_opt_int(alien.get("emblems_looted"), prev.get("emblems_looted"), same_wave),
            "emblems_max": _pick_opt_int(alien.get("emblems_max"), prev.get("emblems_max"), same_wave),
            "spice_looted": _pick_opt_int(alien.get("spice_looted"), prev.get("spice_looted"), same_wave),
            "spice_limit": _pick_opt_int(alien.get("spice_limit"), prev.get("spice_limit"), same_wave),
            "remaining_ships": remaining,
            "assembled_ships": assm_rows,
            "holes": next_holes,
            "hole_blocks": prev.get("hole_blocks", {}) if keep_wave_state else {},
            "blocked_classes": prev.get("blocked_classes", {}) if keep_wave_state else {},
            "class_verdicts": prev.get("class_verdicts", {}) if keep_wave_state else {},
            "probe_timestamps": prev.get("probe_timestamps", []),
            "no_attackable_notified_window": prev.get("no_attackable_notified_window", "") if keep_wave_state else "",
            "last_scan_ts": round(now, 3),
            "last_navi_check_ts": round(now, 3) if navi_has_alien is not None else prev.get("last_navi_check_ts", 0.0),
            "navi_has_alien": navi_has_alien if navi_has_alien is not None else prev.get("navi_has_alien"),
        },
        now_ts=now,
    )


def apply_alien_setup_to_status(
    prev_status: Mapping[str, object] | None,
    parsed_alien: Mapping[str, object],
    *,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Refresh `alien_status` immediately when `alien_wave_setup` succeeds."""
    now = time.time() if now_ts is None else float(now_ts)
    prev = normalize_alien_status(prev_status, now_ts=now)
    assembled = bool(parsed_alien.get("fleet_assembled", False))
    cur_strength = _coerce_opt_int(parsed_alien.get("current_fleet_strength"))
    remaining = _remaining_ships_from_alien_dict(parsed_alien) if assembled else {}
    assm_rows = _norm_assembled_ships(parsed_alien.get("assembled_ships")) if assembled else []
    prev_window = str(prev.get("window") or "").strip()
    next_window = str(parsed_alien.get("wave_window") or prev.get("window") or "").strip()
    next_active = _wave_active_from_alien_dict(parsed_alien)
    same_wave = next_active and (not prev_window or not next_window or prev_window == next_window)
    return normalize_alien_status(
        {
            **prev,
            "window": next_window,
            "time_left": str(parsed_alien.get("time_left") or prev.get("time_left") or "").strip(),
            "time_left_seconds": _pick_opt_int(
                parsed_alien.get("time_left_seconds"), prev.get("time_left_seconds"), same_wave
            ),
            "wave_active": next_active,
            "fleet_assembled": assembled,
            "strength_start": _pick_opt_int(
                parsed_alien.get("start_fleet_strength"), prev.get("strength_start"), same_wave
            ),
            "strength_current": cur_strength if cur_strength is not None else prev.get("strength_current"),
            "attacks_used": _pick_opt_int(parsed_alien.get("attacks_used"), prev.get("attacks_used"), same_wave),
            "attacks_max": _pick_opt_int(parsed_alien.get("attacks_max"), prev.get("attacks_max"), same_wave),
            "emblems_looted": _pick_opt_int(parsed_alien.get("emblems_looted"), prev.get("emblems_looted"), same_wave),
            "emblems_max": _pick_opt_int(parsed_alien.get("emblems_max"), prev.get("emblems_max"), same_wave),
            "spice_looted": _pick_opt_int(parsed_alien.get("spice_looted"), prev.get("spice_looted"), same_wave),
            "spice_limit": _pick_opt_int(parsed_alien.get("spice_limit"), prev.get("spice_limit"), same_wave),
            "remaining_ships": remaining,
            "assembled_ships": assm_rows,
            "hole_blocks": prev.get("hole_blocks", {}) if same_wave else {},
            "blocked_classes": prev.get("blocked_classes", {}) if same_wave else {},
            "class_verdicts": prev.get("class_verdicts", {}) if same_wave else {},
            "no_attackable_notified_window": prev.get("no_attackable_notified_window", "") if same_wave else "",
        },
        now_ts=now,
    )


def apply_alien_attack_launch_to_status(
    prev_status: Mapping[str, object] | None,
    *,
    galaxy: int,
    system: int,
    planned_ships: Mapping[object, object],
    planned_power: float = 0.0,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Update `alien_status` immediately after a live Black Hole attack dispatch."""
    now = time.time() if now_ts is None else float(now_ts)
    cur = clone_alien_status(prev_status, now_ts=now)
    deduct: dict[str, int] = {}
    for raw_k, raw_v in planned_ships.items():
        sid_s = _norm_ship_id_str(raw_k)
        cnt = max(0, _coerce_int(raw_v, 0))
        if sid_s is not None and cnt > 0:
            deduct[sid_s] = deduct.get(sid_s, 0) + cnt

    rem_raw = cur.get("remaining_ships")
    rem: dict[str, int] = dict(rem_raw) if isinstance(rem_raw, Mapping) else {}
    for sid_s, used_cnt in deduct.items():
        if sid_s in rem:
            rem[sid_s] = max(0, int(rem[sid_s]) - used_cnt)
    cur["remaining_ships"] = rem

    assm_raw = cur.get("assembled_ships")
    if isinstance(assm_raw, list):
        for row in assm_raw:
            if not isinstance(row, dict):
                continue
            sid_s = str(max(0, _coerce_int(row.get("ship_id"), 0)))
            if sid_s in deduct:
                row["remaining"] = max(0, _coerce_int(row.get("remaining"), 0) - deduct[sid_s])

    att_used = _coerce_opt_int(cur.get("attacks_used"))
    cur["attacks_used"] = (att_used or 0) + 1

    cur_str = _coerce_opt_int(cur.get("strength_current"))
    if cur_str is not None and planned_power > 0.0:
        cur["strength_current"] = max(0, cur_str - int(round(planned_power)))

    holes_raw = cur.get("holes")
    if isinstance(holes_raw, list):
        for h in holes_raw:
            if not isinstance(h, dict):
                continue
            if _coerce_int(h.get("galaxy"), 0) == int(galaxy) and _coerce_int(h.get("system"), 0) == int(system):
                h["attacked"] = True
    return normalize_alien_status(cur, now_ts=now)


def apply_alien_attack_failure_to_status(
    prev_status: Mapping[str, object] | None,
    *,
    galaxy: int,
    system: int,
    block_seconds: float = ALIEN_HOLE_BLOCK_SECONDS,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Block `(galaxy, system)` in `hole_blocks` for `block_seconds` after `lastAlienFlightError`."""
    now = time.time() if now_ts is None else float(now_ts)
    cur = clone_alien_status(prev_status, now_ts=now)
    blocks_raw = cur.get("hole_blocks")
    blocks: dict[str, float] = dict(blocks_raw) if isinstance(blocks_raw, Mapping) else {}
    blocks[normalize_hole_block_key(galaxy, system)] = now + max(1.0, float(block_seconds))
    cur["hole_blocks"] = blocks
    return normalize_alien_status(cur, now_ts=now)


def apply_alien_class_block_to_status(
    prev_status: Mapping[str, object] | None,
    *,
    level_class: int,
    until_ts: float | None = None,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Block all scanner holes of `level_class` until the wave ends (or `until_ts`)."""
    now = time.time() if now_ts is None else float(now_ts)
    cur = clone_alien_status(prev_status, now_ts=now)
    cls_raw = cur.get("blocked_classes")
    blocked: dict[str, float] = dict(cls_raw) if isinstance(cls_raw, Mapping) else {}
    target_until = compute_wave_end_ts(cur, now_ts=now) if until_ts is None else float(until_ts)
    blocked[str(int(level_class))] = max(now + 60.0, target_until)
    cur["blocked_classes"] = blocked
    return normalize_alien_status(cur, now_ts=now)


def summarize_alien_for_plan_eval(
    status: Mapping[str, object] | None,
    *,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Return compact Alien Wave summary for `plan_eval_samples.empire_json['alien']`."""
    cur = normalize_alien_status(status, now_ts=now_ts)
    holes_raw = cur.get("holes")
    holes = [h for h in holes_raw if isinstance(h, Mapping)] if isinstance(holes_raw, list) else []
    blocks_raw = cur.get("hole_blocks")
    blocks: Mapping[str, object] = blocks_raw if isinstance(blocks_raw, Mapping) else {}
    blocked_cls_raw = cur.get("blocked_classes")
    blocked_cls: Mapping[str, object] = blocked_cls_raw if isinstance(blocked_cls_raw, Mapping) else {}
    verdicts_raw = cur.get("class_verdicts")
    verdicts: Mapping[str, object] = verdicts_raw if isinstance(verdicts_raw, Mapping) else {}

    best_hole_row: Mapping[str, object] | None = None
    best_score: tuple[int, int] | None = None
    for h in holes:
        if bool(h.get("attacked", False)):
            continue
        lvl_opt = _coerce_opt_int(h.get("level_class"))
        if blocked_class_is_active(blocked_cls, lvl_opt, now_ts=now_ts):
            continue
        if lvl_opt is not None:
            v_entry = verdicts.get(str(lvl_opt))
            if isinstance(v_entry, Mapping) and str(v_entry.get("verdict") or "") != "ok":
                continue
        g = _coerce_int(h.get("galaxy"), 0)
        s = _coerce_int(h.get("system"), 0)
        bkey = normalize_hole_block_key(g, s)
        until = _coerce_float(blocks.get(bkey), 0.0)
        if until > 0.0 and (now_ts is None or until > float(now_ts)):
            continue
        emb = max(0, _coerce_int(h.get("reward_emblems"), 0))
        pwr = max(0, _coerce_int(h.get("required_power"), 0))
        score = (emb, -pwr)
        if best_score is None or score > best_score:
            best_score = score
            best_hole_row = h

    best_hole: dict[str, object] | None = None
    if best_hole_row is not None:
        bg = _coerce_int(best_hole_row.get("galaxy"), 0)
        bs = _coerce_int(best_hole_row.get("system"), 0)
        best_hole = {
            "coords": f"{bg:02d}:{bs}",
            "galaxy": bg,
            "system": bs,
            "level_class": _coerce_opt_int(best_hole_row.get("level_class")),
            "required_power": max(0, _coerce_int(best_hole_row.get("required_power"), 0)),
            "reward_emblems": max(0, _coerce_int(best_hole_row.get("reward_emblems"), 0)),
            "reward_spice": max(0, _coerce_int(best_hole_row.get("reward_spice"), 0)),
        }

    return {
        "wave_active": is_wave_window_active(cur, now_ts=now_ts),
        "fleet_assembled": bool(cur.get("fleet_assembled", False)),
        "attacks": {
            "used": _coerce_opt_int(cur.get("attacks_used")),
            "max": _coerce_opt_int(cur.get("attacks_max")),
        },
        "emblems": {
            "looted": _coerce_opt_int(cur.get("emblems_looted")),
            "max": _coerce_opt_int(cur.get("emblems_max")),
        },
        "holes_count": len(holes),
        "class_verdicts": {str(k): v.get("verdict") for k, v in verdicts.items() if isinstance(v, Mapping)},
        "best_hole": best_hole,
    }


__all__ = [
    "ALIEN_HOLE_BLOCK_SECONDS",
    "ALIEN_PROBE_WINDOW_SECONDS",
    "ALIEN_SCAN_INTERVAL_SECONDS",
    "ALIEN_STATUS_META_KEY",
    "alien_status_from_scan_result",
    "apply_alien_attack_failure_to_status",
    "apply_alien_attack_launch_to_status",
    "apply_alien_class_block_to_status",
    "apply_alien_setup_to_status",
    "blocked_class_is_active",
    "clone_alien_status",
    "compute_wave_end_ts",
    "default_alien_status",
    "is_attack_zone_issue_text",
    "is_wave_window_active",
    "normalize_alien_status",
    "normalize_hole_block_key",
    "summarize_alien_for_plan_eval",
]
