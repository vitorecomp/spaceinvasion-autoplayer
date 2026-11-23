"""Shared pure helpers for Interdimensional Transmitter daily spin status (up to 10 free spins/day)."""

from __future__ import annotations

from collections.abc import Mapping
import time

from backend.core.catalog import cap_json_int
from backend.runtime.bridge._db_gateway_common import _clean_str, _safe_float, _safe_int, server_day_key

MAX_TRANSMITTER_SPINS_PER_DAY: int = 10


def _activations_for_day(data: Mapping[str, object], today: str, last_act_day: str) -> int:
    act_day = _clean_str(data.get("activations_today_day")).strip()
    raw_act = data.get("activations_today")
    if act_day == today:
        return max(0, _safe_int(raw_act, 0))
    if act_day == "" and last_act_day == today:
        return max(1, _safe_int(raw_act, 1))
    return 0


def build_transmitter_status(data: Mapping[str, object], *, now_ts: float | None = None) -> dict[str, object]:
    """Compute the normalized transmitter telemetry dictionary from raw persisted/in-memory fields."""
    eff_now = _safe_float(now_ts, time.time()) if now_ts is not None else time.time()
    today = server_day_key(eff_now)
    last_act_day = _clean_str(data.get("last_activated_day")).strip()
    last_chk_day = _clean_str(data.get("last_checked_day")).strip()
    bonus_chk_day = _clean_str(data.get("daily_bonus_checked_day")).strip()
    bonus_col_day = _clean_str(data.get("daily_bonus_collected_day")).strip()
    bonus_avail_day = _clean_str(data.get("daily_bonus_available_day")).strip()
    bonus_avail = bool(data.get("daily_bonus_available", False)) and (bonus_avail_day in ("", today))

    free_rem = data.get("free_spins_remaining")
    free_opt = cap_json_int(max(0, _safe_int(free_rem, 0))) if free_rem is not None else None
    activations_today = _activations_for_day(data, today, last_act_day)

    reached_cap = activations_today >= MAX_TRANSMITTER_SPINS_PER_DAY
    checked_empty_today = last_chk_day == today and free_opt == 0 and bonus_chk_day == today and not bonus_avail
    spun_empty_today = activations_today > 0 and (free_opt is None or (free_opt == 0 and not bonus_avail))
    done_today = reached_cap or checked_empty_today or spun_empty_today

    return {
        "today_day_key": today,
        "due": not done_today,
        "last_activated_day": last_act_day,
        "last_checked_day": last_chk_day,
        "daily_bonus_checked_day": bonus_chk_day,
        "daily_bonus_collected_day": bonus_col_day,
        "daily_bonus_available": bonus_avail,
        "daily_bonus_available_day": bonus_avail_day if bonus_avail else "",
        "last_activated_ts": _safe_float(data.get("last_activated_ts"), 0.0),
        "last_checked_ts": _safe_float(data.get("last_checked_ts"), 0.0),
        "free_spins_remaining": free_opt,
        "last_reward": _clean_str(data.get("last_reward"), 160).strip(),
        "total_activations": cap_json_int(max(0, _safe_int(data.get("total_activations"), 0))),
        "activations_today": cap_json_int(activations_today),
        "activations_today_day": today if activations_today > 0 else "",
    }


def build_transmitter_record_payload(
    cur: Mapping[str, object],
    *,
    activated: bool,
    free_spins_remaining: int | None = None,
    reward: str = "",
    daily_bonus_checked: bool | None = None,
    daily_bonus_collected: bool | None = None,
    daily_bonus_available: bool | None = None,
    ts: float | None = None,
) -> tuple[float, dict[str, object]]:
    """Build the next persisted transmitter state dictionary for DB or in-memory storage."""
    eff_now = round(_safe_float(ts, time.time()) if ts is not None else time.time(), 3)
    today = server_day_key(eff_now)
    cur_norm = build_transmitter_status(cur, now_ts=eff_now)

    checked_day = (
        today if (daily_bonus_checked is True or daily_bonus_collected is True) else cur_norm["daily_bonus_checked_day"]
    )
    collected_day = today if daily_bonus_collected is True else cur_norm["daily_bonus_collected_day"]
    if daily_bonus_available is not None:
        avail_flag = bool(daily_bonus_available)
    elif activated or daily_bonus_collected is True or daily_bonus_checked is True:
        avail_flag = False
    else:
        avail_flag = bool(cur_norm["daily_bonus_available"])

    tot_act = _safe_int(cur_norm["total_activations"], 0)
    prev_today_act = _safe_int(cur_norm["activations_today"], 0)
    next_today_act = prev_today_act + 1 if activated else prev_today_act

    payload: dict[str, object] = {
        "last_activated_day": today if activated else cur_norm["last_activated_day"],
        "last_checked_day": today,
        "daily_bonus_checked_day": checked_day,
        "daily_bonus_collected_day": collected_day,
        "daily_bonus_available": avail_flag,
        "daily_bonus_available_day": today if avail_flag else "",
        "last_activated_ts": eff_now if activated else cur_norm["last_activated_ts"],
        "last_checked_ts": eff_now,
        "free_spins_remaining": (
            cap_json_int(max(0, _safe_int(free_spins_remaining, 0)))
            if free_spins_remaining is not None
            else cur_norm["free_spins_remaining"]
        ),
        "last_reward": _clean_str(reward, 160).strip() if reward else cur_norm["last_reward"],
        "total_activations": cap_json_int(tot_act + 1) if activated else tot_act,
        "activations_today": cap_json_int(next_today_act),
        "activations_today_day": today if next_today_act > 0 else "",
    }
    return eff_now, payload


def apply_daily_bonus_seen_payload(
    cur: Mapping[str, object],
    *,
    present: bool,
    ts: float | None = None,
) -> tuple[float, bool, dict[str, object]]:
    """Compute updated transmitter state when the Command Central bonus banner is passively observed."""
    eff_now = round(_safe_float(ts, time.time()) if ts is not None else time.time(), 3)
    today = server_day_key(eff_now)
    cur_norm = build_transmitter_status(cur, now_ts=eff_now)
    if present:
        if (
            cur_norm["last_activated_day"] == today
            or cur_norm["daily_bonus_collected_day"] == today
            or cur_norm["daily_bonus_available"]
        ):
            return eff_now, False, dict(cur_norm)
        new_avail = True
    else:
        if not cur_norm["daily_bonus_available"]:
            return eff_now, False, dict(cur_norm)
        new_avail = False
    payload = {k: v for k, v in cur_norm.items() if k not in ("today_day_key", "due")}
    payload["daily_bonus_available"] = new_avail
    payload["daily_bonus_available_day"] = today if new_avail else ""
    return eff_now, True, payload
