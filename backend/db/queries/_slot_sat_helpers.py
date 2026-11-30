"""Internal SQL and event-aggregation helpers for ``backend.db.queries._slot_saturation``."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
import json
import statistics

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.core.coercion import coerce_int
from backend.core.coords import normalize_coords
from backend.core.hostile_alerts import DEFAULT_COLONY_ESCAPE_RESERVED_SLOTS, effective_non_escape_slots
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources, game_state_from_dict
from backend.db.models import LatestStateHot, LootRecycleHourly, StrategyConfigStore
from backend.db.queries._action_window_cache import CachedActionRow
from backend.db.repos._battle_loot import load_battle_stub_hourly_buckets
from backend.db.repos._helpers import RESOURCE_KEYS, to_float, to_int

MIN_SLOT_SAT_SAMPLES: int = 60
MIN_PLANET_MARGINAL_SAMPLES: int = 20
_MIN_MARGINAL_SAMPLES: int = 3
_DEFAULT_SHARES_WINDOW_S: float = 48.0 * 3600.0
_EXCLUDED_MARGINAL_PLAN_TAGS: frozenset[str] = frozenset({"event_rubble", "manual_queue"})


def _parse_json_obj(raw: object, *, expect_list: bool = False) -> object:
    if isinstance(raw, list if expect_list else Mapping):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list if expect_list else Mapping):
                return parsed
        except (ValueError, TypeError):
            return [] if expect_list else {}
    return [] if expect_list else {}


def _percentile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = max(0.0, min(1.0, q)) * (len(sorted_vals) - 1)
    lo = int(pos)
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _resource_shares_48h(
    session: Session,
    since_ts: float,
    *,
    use_recycled: bool,
    end_ts_excl: float | None = None,
) -> dict[str, float]:
    since_bucket = int(since_ts // 3600.0)
    row = session.execute(
        select(
            func.coalesce(func.sum(LootRecycleHourly.recycled_pig_iron), 0.0),
            func.coalesce(func.sum(LootRecycleHourly.recycled_metal), 0.0),
            func.coalesce(func.sum(LootRecycleHourly.recycled_kryptonite), 0.0),
            func.coalesce(func.sum(LootRecycleHourly.recycled_spice), 0.0),
            func.coalesce(func.sum(LootRecycleHourly.stolen_pig_iron), 0.0),
            func.coalesce(func.sum(LootRecycleHourly.stolen_metal), 0.0),
            func.coalesce(func.sum(LootRecycleHourly.stolen_kryptonite), 0.0),
            func.coalesce(func.sum(LootRecycleHourly.stolen_spice), 0.0),
        ).where(LootRecycleHourly.hour_bucket >= since_bucket)
    ).one()
    rec_vals = [max(0.0, to_float(row[i], 0.0)) for i in range(4)]
    atk_vals = [max(0.0, to_float(row[4 + i], 0.0)) for i in range(4)]
    eff_end_excl = (
        float(end_ts_excl) if end_ts_excl is not None else float(since_ts) + _DEFAULT_SHARES_WINDOW_S + 3600.0
    )
    stub_map = load_battle_stub_hourly_buckets(session, start_ts=float(since_ts), end_ts_excl=eff_end_excl)
    if stub_map:
        hb_rows = session.execute(
            select(LootRecycleHourly.hour_bucket, LootRecycleHourly.stolen_total).where(
                LootRecycleHourly.hour_bucket.in_(list(stub_map))
            )
        ).all()
        existing_tot = {to_int(hb_r[0], 0): max(0.0, to_float(hb_r[1], 0.0)) for hb_r in hb_rows}
        for hb, (booked_raw, sp, sm, sk, ss, _cnt) in stub_map.items():
            stub_raw = sp + sm + sk + ss
            if stub_raw <= 0.0:
                continue
            gap = max(0.0, (booked_raw + stub_raw) - existing_tot.get(hb, 0.0))
            if gap > 1.0:
                scale = min(1.0, gap / stub_raw)
                atk_vals[0] += sp * scale
                atk_vals[1] += sm * scale
                atk_vals[2] += sk * scale
                atk_vals[3] += ss * scale
    chosen = rec_vals if (use_recycled and sum(rec_vals) > 0.0) else (atk_vals if sum(atk_vals) > 0.0 else rec_vals)
    tot = sum(chosen)
    if tot <= 0.0:
        return {rk: 0.25 for rk in RESOURCE_KEYS}
    return {rk: chosen[i] / tot for i, rk in enumerate(RESOURCE_KEYS)}


def _is_running_eval_sample(raw_empire: object) -> bool:
    emp = _parse_json_obj(raw_empire)
    if not isinstance(emp, Mapping):
        return True
    if bool(emp.get("paused")) or bool(emp.get("captcha_blocked")):
        return False
    rt = emp.get("runtime")
    if isinstance(rt, Mapping) and (bool(rt.get("paused")) or bool(rt.get("captcha_blocked"))):
        return False
    return True


def _count_non_spy_flights(slots: Mapping[str, object]) -> int:
    missions = slots.get("missions")
    used = max(0, to_int(slots.get("used"), 0))
    if isinstance(missions, Mapping) and (missions or used == 0):
        return sum(max(0, to_int(cnt, 0)) for mk, cnt in missions.items() if str(mk).strip().lower() != "spy")
    explicit_non_spy = slots.get("non_spy")
    if explicit_non_spy is not None:
        return max(0, to_int(explicit_non_spy, 0))
    return used


def _planet_b10_level(planet: object) -> int:
    bld_fn = getattr(planet, "building_level", None)
    if callable(bld_fn):
        return max(0, coerce_int(bld_fn(10), 0))
    bmap = getattr(planet, "buildings", None)
    return max(0, coerce_int(bmap.get("b10"), 0)) if isinstance(bmap, Mapping) else 0


def _load_latest_state_and_reserved(
    session: Session,
    *,
    state_override: object = None,
    colony_reserved_override: int | None = None,
) -> tuple[GameState | None, dict[int, PlanetState], int]:
    colony_reserved = (
        max(0, int(colony_reserved_override))
        if colony_reserved_override is not None
        else DEFAULT_COLONY_ESCAPE_RESERVED_SLOTS
    )
    if colony_reserved_override is None:
        raw_cfg = session.execute(
            select(StrategyConfigStore.config_json).order_by(StrategyConfigStore.id.desc()).limit(1)
        ).scalar_one_or_none()
        cfg_obj = _parse_json_obj(raw_cfg)
        if isinstance(cfg_obj, Mapping) and cfg_obj.get("colony_escape_reserved_slots") is not None:
            colony_reserved = max(0, to_int(cfg_obj.get("colony_escape_reserved_slots"), colony_reserved))

    eff_state: GameState | None = state_override if isinstance(state_override, GameState) else None
    if eff_state is None and state_override is None:
        raw_state = session.execute(
            select(LatestStateHot.state_json).order_by(LatestStateHot.id.desc()).limit(1)
        ).scalar_one_or_none()
        st_obj = _parse_json_obj(raw_state)
        if isinstance(st_obj, Mapping) and st_obj:
            try:
                eff_state = game_state_from_dict(dict(st_obj))
            except (ValueError, TypeError, KeyError):
                eff_state = None

    planets_src = eff_state.planets if eff_state is not None else getattr(state_override, "planets", ())
    latest_planets: dict[int, PlanetState] = {}
    for p in planets_src or ():
        if isinstance(p, PlanetState) and int(p.planet_id) > 0:
            latest_planets[int(p.planet_id)] = p
    return eff_state, latest_planets, colony_reserved


def _resolve_current_limit(
    pid: int,
    *,
    latest_state: GameState | None,
    latest_planets: Mapping[int, PlanetState],
    last_sample_lim: int,
    last_sample_lvl: int,
) -> tuple[int, int]:
    rs = getattr(latest_state, "raid_stats", None) if latest_state is not None else None
    limits = rs.get("fleet_slot_limits") if isinstance(rs, Mapping) else None
    if isinstance(limits, Mapping):
        raw_lim = limits.get(pid) if pid in limits else limits.get(str(pid))
        if raw_lim is not None:
            lim_i = to_int(raw_lim, -1)
            if lim_i > 0:
                lp = latest_planets.get(pid)
                cur_lvl = _planet_b10_level(lp) if lp is not None else last_sample_lvl
                return lim_i, cur_lvl
    lp = latest_planets.get(pid)
    if lp is not None:
        cur_lvl = _planet_b10_level(lp)
        if last_sample_lim > 0 and last_sample_lvl > 0:
            if cur_lvl == last_sample_lvl:
                return last_sample_lim, cur_lvl
            off = max(0, min(1, last_sample_lim - last_sample_lvl))
            return max(1, cur_lvl + off), cur_lvl
        if last_sample_lim > 0 and last_sample_lvl == 0 and cur_lvl == 0:
            return last_sample_lim, 0
        return max(1, 1 + cur_lvl), cur_lvl
    return last_sample_lim, last_sample_lvl


def _is_excluded_marginal_flight(det: Mapping[str, object]) -> bool:
    plan_raw = det.get("plan")
    plan_map = plan_raw if isinstance(plan_raw, Mapping) else {}
    tag = str(plan_map.get("tag") or det.get("plan_tag") or det.get("tag") or "").strip().lower()
    if tag in _EXCLUDED_MARGINAL_PLAN_TAGS:
        return True
    if det.get("manual_queue_id") is not None or plan_map.get("manual_queue_id") is not None:
        return True
    if bool(det.get("rubble_event")) or bool(det.get("is_rubble_event")) or bool(det.get("manual")):
        return True
    reason = str(plan_map.get("reason") or det.get("reason") or "").strip()
    return reason.startswith(("Rubblefields event:", "User Queue #"))


def _collect_action_history_events(
    act_rows: Sequence[object],
    since_ts: float,
    coords_by_pid: dict[int, str],
) -> tuple[dict[int, list[tuple[float, float, bool]]], list[float], list[float], dict[int, list[float]]]:
    events_by_pid: dict[int, list[tuple[float, float, bool]]] = defaultdict(list)
    rec_rphs: list[float] = []
    atk_rphs: list[float] = []
    rec_rphs_by_pid: dict[int, list[float]] = defaultdict(list)
    for item in act_rows:
        if isinstance(item, CachedActionRow):
            det: Mapping[str, object] = item.details
            raw_pid: object = item.planet_id
            raw_coords: object = item.planet_coords
            row_ts: object = item.ts
            raw_kind: object = item.kind
            raw_prio: object = item.priority
        elif isinstance(item, tuple) and len(item) >= 6:
            row_ts, raw_kind, raw_prio, raw_pid, raw_coords, raw_details = item[:6]
            det_obj = _parse_json_obj(raw_details)
            det = det_obj if isinstance(det_obj, Mapping) else {}
        else:
            continue
        pid = to_int(det.get("origin_planet_id"), 0) or to_int(raw_pid, 0)
        if pid <= 0:
            continue
        norm_c = normalize_coords(str(raw_coords or ""))
        if norm_c and pid not in coords_by_pid:
            coords_by_pid[pid] = norm_c
        ts_f = to_float(row_ts, 0.0)
        kind_u = str(raw_kind or "").upper()
        prio_u = str(raw_prio or "").upper()
        rt_s = to_float(det.get("flight_seconds_round_trip"), 0.0)
        dur_s = 0.5 * rt_s if (rt_s > 0.0 and kind_u in ("STATION", "COLONIZE")) else (rt_s if rt_s > 0.0 else 1800.0)
        cls_raw = str(det.get("slot_class") or "").strip().lower()
        is_hi = (
            prio_u in ("P0", "P1")
            or kind_u in ("TRANSPORT", "STATION", "COLONIZE", "ESCAPE_FLIGHT")
            or (kind_u == "ATTACK" and cls_raw != "low")
        )
        events_by_pid[pid].append((ts_f, ts_f + dur_s, is_hi))
        if ts_f >= since_ts and not _is_excluded_marginal_flight(det):
            rph = to_float(det.get("value_per_slot_hour"), 0.0)
            if rph > 0.0:
                if kind_u == "RECYCLE" or cls_raw == "low":
                    rec_rphs.append(rph)
                    rec_rphs_by_pid[pid].append(rph)
                elif kind_u == "ATTACK":
                    atk_rphs.append(rph)
    return events_by_pid, rec_rphs, atk_rphs, rec_rphs_by_pid


def _resolve_marginal_rph(rec_rphs: list[float], atk_rphs: list[float]) -> tuple[float, str]:
    if len(rec_rphs) >= _MIN_MARGINAL_SAMPLES or (rec_rphs and not atk_rphs):
        return float(statistics.median(rec_rphs)), "measured_recycle_median"
    if atk_rphs:
        return _percentile(sorted(atk_rphs), 0.10), "measured_attack_p10"
    return 0.0, "none"


def _build_empty_eval_entry(
    pid: int,
    *,
    coords: str,
    latest_state: GameState | None,
    latest_planets: Mapping[int, PlanetState],
    eff_reserved: int,
) -> dict[str, object]:
    cur_lim, cur_lvl = _resolve_current_limit(
        pid,
        latest_state=latest_state,
        latest_planets=latest_planets,
        last_sample_lim=-1,
        last_sample_lvl=0,
    )
    p_obj = latest_planets.get(pid) or PlanetState(
        planet_id=pid,
        name="",
        coords=coords,
        planet_type="normal",
        temperature=0,
        fields_used=0,
        fields_max=0,
        resources=Resources(),
        storage=Resources(),
        energy=EnergyBalance(),
    )
    usable_lim = (
        effective_non_escape_slots(cur_lim, p_obj, state=latest_state, colony_reserved=eff_reserved)
        if cur_lim > 0
        else 0
    )
    return {
        "planet_id": pid,
        "samples": 0,
        "min_samples": MIN_SLOT_SAT_SAMPLES,
        "running_samples_total": 0,
        "paused_skipped": 0,
        "current_limit": cur_lim,
        "last_limit": cur_lim,
        "last_level": cur_lvl,
        "usable_limit": usable_lim,
        "sat_samples": 0,
        "sat_share": 0.0,
        "mean_flights_48h": 0.0,
        "peak_flights_48h": 0,
        "peak_hi_p01_48h": 0,
        "peak_total_48h": 0,
        "hi_cap_samples": 0,
        "total_cap_samples": 0,
    }


__all__ = [
    "MIN_PLANET_MARGINAL_SAMPLES",
    "MIN_SLOT_SAT_SAMPLES",
    "_MIN_MARGINAL_SAMPLES",
    "_build_empty_eval_entry",
    "_collect_action_history_events",
    "_count_non_spy_flights",
    "_is_running_eval_sample",
    "_load_latest_state_and_reserved",
    "_parse_json_obj",
    "_percentile",
    "_planet_b10_level",
    "_resolve_current_limit",
    "_resolve_marginal_rph",
    "_resource_shares_48h",
]
