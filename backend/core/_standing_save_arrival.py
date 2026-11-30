"""Standing-save return ETA extraction, arrival maturation checks, and 1-page Hub queue pruning."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
import math
import time
from typing import Any

from backend.core._inflight import parse_ship_counts_text
from backend.core._model_types import GameState
from backend.core.coercion import coerce_finite_float, coerce_int, coerce_optional_finite_float
from backend.core.coords import normalize_coords

STANDING_SAVE_ARRIVAL_WAKEUP_BUFFER_SECONDS: float = 4.0
STANDING_SAVE_HUB_RECHECK_COOLDOWN_SECONDS: float = 15.0
_CLOCK_SKEW_PRESERVE_SECONDS: float = 90.0
_STARBASE_KEY: str = "s16"


def standing_save_enabled_in_config(config: object | None) -> bool:
    """Return True when standing starbase saves are enabled (or `config` is omitted)."""
    if config is None:
        return True
    return bool(getattr(config, "allow_fleetsave", False)) and bool(
        getattr(config, "starbase_standing_save_enabled", True)
    )


def extract_standing_save_queue_eta(
    job: object,
    *,
    state_ts: float = 0.0,
) -> tuple[bool, int, float | None, bool, bool]:
    """Return `(is_standing_queue, s16_qty, eta_ts, is_returning, arrived_now_no_fin)` for a queue job."""
    cat = str(getattr(job, "category", "") or "").strip().lower()
    if cat != "fleet" or bool(getattr(job, "hostile", False)):
        return False, 0, None, False, False
    name_s = str(getattr(job, "name", "") or "")
    name_l = name_s.strip().lower()
    det_s = str(getattr(job, "detail", "") or "")
    det_l = det_s.strip().lower()
    if det_l.startswith(("shipyard", "weapons factory")) or ("save" not in name_l and "escape" not in name_l):
        return False, 0, None, False, False
    s16_qty = max(0, int(parse_ship_counts_text(det_s).get(_STARBASE_KEY, 0)))
    if s16_qty <= 0:
        return False, 0, None, False, False
    is_ret = "↩" in name_s or det_l.startswith("returning")
    fin_ts = coerce_optional_finite_float(getattr(job, "finish_ts", None), None)
    ret_ts = coerce_optional_finite_float(getattr(job, "return_finish_ts", None), None)
    rem_s = coerce_optional_finite_float(getattr(job, "remaining_seconds", None), None)
    if is_ret:
        if fin_ts is not None and fin_ts > 0.0:
            return True, s16_qty, fin_ts, True, False
        if rem_s is not None and rem_s <= 0.0:
            return True, s16_qty, None, True, True
        if state_ts > 0.0 and rem_s is not None and rem_s > 0.0:
            return True, s16_qty, state_ts + rem_s, True, False
        return True, s16_qty, None, True, False
    if ret_ts is not None and ret_ts > 0.0:
        return True, s16_qty, ret_ts, False, False
    return True, s16_qty, None, False, False


def _planet_id_by_coords(state: object | None) -> dict[str, int]:
    if state is None:
        return {}
    out: dict[str, int] = {}
    for planet in getattr(state, "planets", None) or ():
        pid = int(getattr(planet, "planet_id", 0) or 0)
        nc = normalize_coords(str(getattr(planet, "coords", "") or ""))
        if pid > 0 and nc:
            out[nc] = pid
    return out


def collect_standing_save_return_etas(
    state: object | None,
    config: object | None = None,
) -> tuple[tuple[float, int, int], ...]:
    """Return sorted `(eta_ts, planet_id, s16_qty)` entries for in-flight standing-save `s16` fleets."""
    if state is None or not standing_save_enabled_in_config(config):
        return ()
    st_ts = coerce_finite_float(getattr(state, "timestamp", 0.0), 0.0)
    by_coords = _planet_id_by_coords(state)
    entries: list[tuple[float, int, int]] = []
    for job in getattr(state, "active_queues", None) or ():
        is_sv, s16_qty, eta_ts, _is_ret, _arr_no_fin = extract_standing_save_queue_eta(job, state_ts=st_ts)
        if not is_sv or eta_ts is None or eta_ts <= 0.0:
            continue
        orig_c = normalize_coords(str(getattr(job, "origin_coords", "") or ""))
        entries.append((float(eta_ts), by_coords.get(orig_c, 0), s16_qty))
    entries.sort(key=lambda item: (item[0], item[1], -item[2]))
    return tuple(entries)


def matured_standing_save_keys(
    state: object | None,
    config: object | None = None,
    *,
    now_wall: float,
    buffer_seconds: float = STANDING_SAVE_ARRIVAL_WAKEUP_BUFFER_SECONDS,
) -> tuple[tuple[int, int, float], ...]:
    """Return `(planet_id, eta_round, eta_ts)` keys for matured standing-save returns at `now_wall`."""
    if state is None or now_wall <= 0.0 or not standing_save_enabled_in_config(config):
        return ()
    st_ts = coerce_finite_float(getattr(state, "timestamp", 0.0), 0.0)
    by_coords = _planet_id_by_coords(state)
    buf = max(0.0, float(buffer_seconds))
    out: list[tuple[int, int, float]] = []
    for job in getattr(state, "active_queues", None) or ():
        is_sv, _s16_qty, eta_ts, _is_ret, arr_no_fin = extract_standing_save_queue_eta(job, state_ts=st_ts)
        if not is_sv:
            continue
        orig_c = normalize_coords(str(getattr(job, "origin_coords", "") or ""))
        pid = by_coords.get(orig_c, 0)
        if arr_no_fin:
            out.append((pid, 0, now_wall))
        elif eta_ts is not None and eta_ts > 0.0 and now_wall >= eta_ts + buf:
            out.append((pid, int(round(eta_ts)), eta_ts))
    return tuple(out)


def has_matured_standing_save_return(
    state: object | None,
    config: object | None = None,
    *,
    now_wall: float,
    buffer_seconds: float = STANDING_SAVE_ARRIVAL_WAKEUP_BUFFER_SECONDS,
    checked_etas: Mapping[tuple[int, int], tuple[float, bool]] | None = None,
    retry_cooldown_s: float = STANDING_SAVE_HUB_RECHECK_COOLDOWN_SECONDS,
    now_mono: float | None = None,
) -> bool:
    """Return True when a standing-save return ETA has matured (+buffer) and is not in retry cooldown."""
    matured = matured_standing_save_keys(state, config, now_wall=now_wall, buffer_seconds=buffer_seconds)
    if not matured:
        return False
    if not checked_etas:
        return True
    eff_mono = time.monotonic() if now_mono is None else float(now_mono)
    buf = max(0.0, float(buffer_seconds))
    for pid, eta_key, eta_ts in matured:
        rec = checked_etas.get((pid, eta_key))
        if rec is None:
            return True
        prev_mono, prev_past_buf = rec
        is_past_buf = now_wall >= eta_ts + buf
        if (not prev_past_buf and is_past_buf) or (eff_mono - float(prev_mono)) >= float(retry_cooldown_s):
            return True
    return False


def _planet_s16_by_pid(state: GameState | None) -> dict[int, int]:
    if state is None:
        return {}
    return {
        int(getattr(p, "planet_id", 0) or 0): max(
            0, coerce_int((getattr(p, "ships", None) or {}).get(_STARBASE_KEY, 0), 0)
        )
        for p in (state.planets or ())
    }


def preserve_unlanded_standing_save_queues(
    prev: GameState | None,
    merged: GameState,
    *,
    now_wall: float,
) -> GameState:
    """Keep recently-matured standing-save queues if `F_planets` shows zero `s16` gain (clock skew guard)."""
    if prev is None or not prev.active_queues:
        return merged
    prev_s16, new_s16 = _planet_s16_by_pid(prev), _planet_s16_by_pid(merged)
    by_coords = _planet_id_by_coords(merged) or _planet_id_by_coords(prev)
    st_ts = coerce_finite_float(getattr(prev, "timestamp", 0.0), 0.0)
    existing_keys = {
        (
            str(getattr(q, "category", "") or "").lower(),
            normalize_coords(str(getattr(q, "origin_coords", "") or "")),
            str(getattr(q, "name", "") or ""),
            str(getattr(q, "detail", "") or ""),
        )
        for q in (merged.active_queues or ())
    }
    restore: list[Any] = []
    for q in prev.active_queues or ():
        is_sv, s16_qty, eta_ts, is_ret, arr_no_fin = extract_standing_save_queue_eta(q, state_ts=st_ts)
        if not is_sv or eta_ts is None or (not is_ret and eta_ts > now_wall):
            continue
        age_past = now_wall - eta_ts
        if age_past < 0.0 or age_past > _CLOCK_SKEW_PRESERVE_SECONDS:
            continue
        orig_c = normalize_coords(str(getattr(q, "origin_coords", "") or ""))
        gain = max(0, new_s16.get(by_coords.get(orig_c, 0), 0) - prev_s16.get(by_coords.get(orig_c, 0), 0))
        if gain >= s16_qty or (gain > 0 and not arr_no_fin):
            continue
        qkey = ("fleet", orig_c, str(getattr(q, "name", "") or ""), str(getattr(q, "detail", "") or ""))
        if qkey not in existing_keys:
            restore.append(q)
            existing_keys.add(qkey)
    return replace(merged, active_queues=tuple([*(merged.active_queues or ()), *restore])) if restore else merged


def prune_arrived_standing_save_queues(
    prev: GameState | None,
    new_state: GameState,
    *,
    now_wall: float,
    buffer_seconds: float = STANDING_SAVE_ARRIVAL_WAKEUP_BUFFER_SECONDS,
) -> GameState:
    """Drop standing-save `s16` fleet queues whose arrival was observed on `new_state.planets`."""
    if not new_state.active_queues:
        return new_state
    prev_s16, new_s16 = _planet_s16_by_pid(prev), _planet_s16_by_pid(new_state)
    gain_by_pid = {pid: max(0, cnt - prev_s16.get(pid, 0)) for pid, cnt in new_s16.items()}
    by_coords = _planet_id_by_coords(new_state)
    st_ts = coerce_finite_float(getattr(new_state, "timestamp", 0.0), 0.0)
    buf = max(0.0, float(buffer_seconds))
    cands: list[tuple[int, float, int, int, int, bool]] = []
    for idx, q in enumerate(new_state.active_queues or ()):
        is_sv, s16_qty, eta_ts, _is_ret, arr_no_fin = extract_standing_save_queue_eta(q, state_ts=st_ts)
        if not is_sv:
            continue
        if eta_ts is not None and (eta_ts - now_wall) > 300.0:
            continue
        pid = by_coords.get(normalize_coords(str(getattr(q, "origin_coords", "") or "")), 0)
        eta_passed = arr_no_fin or (eta_ts is not None and now_wall >= eta_ts + buf)
        eff_eta = float("-inf") if arr_no_fin else (float(eta_ts) if eta_ts is not None else now_wall)
        cands.append((0 if eta_passed else 1, eff_eta, idx, pid, s16_qty, eta_passed))

    drop_indices: set[int] = set()
    for _prio, _eta, idx, pid, s16_qty, eta_passed in sorted(cands):
        gain = gain_by_pid.get(pid, 0)
        if gain >= s16_qty > 0:
            gain_by_pid[pid] = gain - s16_qty
            drop_indices.add(idx)
            continue
        if prev is None and eta_passed and new_s16.get(pid, 0) >= s16_qty:
            drop_indices.add(idx)

    if not drop_indices:
        return new_state
    kept = tuple(q for idx, q in enumerate(new_state.active_queues or ()) if idx not in drop_indices)
    return replace(new_state, active_queues=kept)


def min_standing_save_eta_seconds(
    state: GameState | None,
    config: object | None = None,
    *,
    now_wall: float,
    buffer_seconds: float = STANDING_SAVE_ARRIVAL_WAKEUP_BUFFER_SECONDS,
) -> float | None:
    """Return soonest seconds until a known standing-save return reaches `ETA + buffer` (0.0 if overdue)."""
    etas = collect_standing_save_return_etas(state, config)
    if not etas or now_wall <= 0.0 or not math.isfinite(now_wall):
        return None
    return max(0.0, etas[0][0] + max(0.0, float(buffer_seconds)) - now_wall)


def has_matured_non_standing_fleet_queue(state: GameState | None, *, now_wall: float) -> bool:
    """Return True when any non-standing-save fleet queue entry has reached its `finish_ts`."""
    if state is None or now_wall <= 0.0:
        return False
    st_ts = coerce_finite_float(getattr(state, "timestamp", 0.0), 0.0)
    for job in state.active_queues or ():
        if str(getattr(job, "category", "") or "").strip().lower() != "fleet":
            continue
        if extract_standing_save_queue_eta(job, state_ts=st_ts)[0]:
            continue
        fin = getattr(job, "finish_ts", None)
        if isinstance(fin, (int, float)) and not isinstance(fin, bool) and fin > 0.0 and fin <= now_wall:
            return True
    return False
