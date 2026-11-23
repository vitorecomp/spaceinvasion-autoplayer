"""Shared pure helpers for free Building Upgrade slot status and daily attempt tracking."""

from __future__ import annotations

from collections.abc import Mapping
import time

from backend.core.catalog import cap_json_int
from backend.core.redaction import redact_text
from backend.planner.heuristics import MAX_BUILDING_UPGRADES_PER_DAY, select_next_building_upgrade
from backend.runtime.bridge._db_gateway_common import _clean_str, _safe_float, _safe_int, server_day_key


def normalize_building_upgrades_map(raw: object) -> dict[str, dict[str, object]]:
    """Normalize per-building upgrade slot info into JSON-safe string-keyed dicts."""
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, dict[str, object]] = {}
    for raw_k, raw_v in raw.items():
        bid = _safe_int(raw_k, 0)
        if bid <= 0 or not isinstance(raw_v, Mapping):
            continue
        active_cnt = cap_json_int(max(0, _safe_int(raw_v.get("active"), 0)))
        max_cnt = cap_json_int(max(0, _safe_int(raw_v.get("max"), 0)))
        out[str(bid)] = {
            "active": active_cnt,
            "max": max_cnt,
            "has_free_link": bool(raw_v.get("has_free_link", False)),
        }
    return out


def _activations_for_day(data: Mapping[str, object], today: str, last_success_day: str) -> int:
    act_day = _clean_str(data.get("activations_today_day")).strip()
    raw_act = data.get("activations_today")
    if act_day == today:
        return max(0, _safe_int(raw_act, 0))
    if act_day == "" and last_success_day == today:
        return max(1, _safe_int(raw_act, 1))
    return 0


def build_building_upgrade_status(data: Mapping[str, object], *, now_ts: float | None = None) -> dict[str, object]:
    """Compute normalized `building_upgrades` dashboard/planner status from raw persisted fields."""
    eff_now = _safe_float(now_ts, time.time()) if now_ts is not None else time.time()
    today = server_day_key(eff_now)
    last_attempt_day = _clean_str(data.get("last_attempt_day")).strip()
    last_success_day = _clean_str(data.get("last_success_day")).strip()
    last_failure_day = _clean_str(data.get("last_failure_day")).strip()
    raw_ok = data.get("last_attempt_ok")
    last_attempt_ok = bool(raw_ok) if isinstance(raw_ok, bool) else None
    raw_bid = data.get("last_attempt_building_id")
    last_attempt_bid = cap_json_int(_safe_int(raw_bid, 0)) if raw_bid is not None else None
    if last_attempt_bid == 0:
        last_attempt_bid = None

    buildings = normalize_building_upgrades_map(data.get("buildings"))
    next_bid = select_next_building_upgrade(buildings) if buildings else None
    attempted_today = last_attempt_day == today
    failed_today = last_failure_day == today or (attempted_today and last_attempt_ok is False)
    activations_today = _activations_for_day(data, today, last_success_day)
    due = bool(next_bid is not None and not failed_today and activations_today < MAX_BUILDING_UPGRADES_PER_DAY)

    return {
        "today_day_key": today,
        "due": due,
        "attempted_today": attempted_today,
        "failed_today": failed_today,
        "last_attempt_day": last_attempt_day,
        "last_attempt_ts": _safe_float(data.get("last_attempt_ts"), 0.0),
        "last_attempt_ok": last_attempt_ok,
        "last_attempt_building_id": last_attempt_bid,
        "last_success_day": last_success_day,
        "last_success_ts": _safe_float(data.get("last_success_ts"), 0.0),
        "last_failure_day": last_failure_day,
        "last_failure_ts": _safe_float(data.get("last_failure_ts"), 0.0),
        "last_failure_reason": redact_text(_clean_str(data.get("last_failure_reason"), 400).strip()),
        "total_activations": cap_json_int(max(0, _safe_int(data.get("total_activations"), 0))),
        "activations_today": cap_json_int(activations_today),
        "activations_today_day": today if activations_today > 0 else "",
        "next_building_id": next_bid,
        "buildings": buildings,
    }


def build_building_upgrade_observed_payload(
    cur: Mapping[str, object],
    upgrades: Mapping[str, object] | Mapping[int, dict[str, object]],
    *,
    ts: float | None = None,
) -> tuple[float, dict[str, object]]:
    """Build updated persisted state when `internalEconomy` building upgrade panel is parsed."""
    eff_now = round(_safe_float(ts, time.time()) if ts is not None else time.time(), 3)
    cur_norm = build_building_upgrade_status(cur, now_ts=eff_now)
    buildings = normalize_building_upgrades_map(upgrades)
    payload: dict[str, object] = {
        "last_attempt_day": cur_norm["last_attempt_day"],
        "last_attempt_ts": cur_norm["last_attempt_ts"],
        "last_attempt_ok": cur_norm["last_attempt_ok"],
        "last_attempt_building_id": cur_norm["last_attempt_building_id"],
        "last_success_day": cur_norm["last_success_day"],
        "last_success_ts": cur_norm["last_success_ts"],
        "last_failure_day": cur_norm["last_failure_day"],
        "last_failure_ts": cur_norm["last_failure_ts"],
        "last_failure_reason": cur_norm["last_failure_reason"],
        "total_activations": cur_norm["total_activations"],
        "activations_today": cur_norm["activations_today"],
        "activations_today_day": cur_norm["activations_today_day"],
        "buildings": buildings if buildings else cur_norm["buildings"],
    }
    return eff_now, payload


def build_building_upgrade_attempt_payload(
    cur: Mapping[str, object],
    *,
    succeeded: bool,
    building_id: int | None = None,
    reason: str = "",
    upgrades: Mapping[str, object] | Mapping[int, dict[str, object]] | None = None,
    ts: float | None = None,
) -> tuple[float, dict[str, object]]:
    """Build updated persisted state after an `ACTIVATE_BUILDING_UPGRADE` execution attempt."""
    eff_now = round(_safe_float(ts, time.time()) if ts is not None else time.time(), 3)
    today = server_day_key(eff_now)
    cur_norm = build_building_upgrade_status(cur, now_ts=eff_now)
    tot_act = _safe_int(cur_norm["total_activations"], 0)
    prev_today_act = _safe_int(cur_norm["activations_today"], 0)
    next_today_act = prev_today_act + 1 if succeeded else prev_today_act
    parsed_buildings = normalize_building_upgrades_map(upgrades)
    clean_reason = redact_text(_clean_str(reason, 400).strip()) if not succeeded else ""

    payload: dict[str, object] = {
        "last_attempt_day": today,
        "last_attempt_ts": eff_now,
        "last_attempt_ok": bool(succeeded),
        "last_attempt_building_id": (
            cap_json_int(building_id)
            if building_id is not None and building_id > 0
            else cur_norm["last_attempt_building_id"]
        ),
        "last_success_day": today if succeeded else cur_norm["last_success_day"],
        "last_success_ts": eff_now if succeeded else cur_norm["last_success_ts"],
        "last_failure_day": cur_norm["last_failure_day"] if succeeded else today,
        "last_failure_ts": cur_norm["last_failure_ts"] if succeeded else eff_now,
        "last_failure_reason": cur_norm["last_failure_reason"] if succeeded else clean_reason,
        "total_activations": cap_json_int(tot_act + 1) if succeeded else tot_act,
        "activations_today": cap_json_int(next_today_act),
        "activations_today_day": today if next_today_act > 0 else "",
        "buildings": parsed_buildings if parsed_buildings else cur_norm["buildings"],
    }
    return eff_now, payload
