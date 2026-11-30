"""48h per-planet fleet-slot saturation and measured marginal yield queries."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
import statistics

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.coords import normalize_coords
from backend.core.hostile_alerts import effective_non_escape_slots
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.db.models import ActionHistory, PlanEvalSample
from backend.db.queries._slot_sat_helpers import (
    MIN_PLANET_MARGINAL_SAMPLES,
    MIN_SLOT_SAT_SAMPLES,
    _build_empty_eval_entry,
    _collect_action_history_events,
    _count_non_spy_flights,
    _is_running_eval_sample,
    _load_latest_state_and_reserved,
    _parse_json_obj,
    _percentile,
    _resolve_current_limit,
    _resolve_marginal_rph,
    _resource_shares_48h,
)
from backend.db.repos._helpers import RESOURCE_KEYS, to_int

_WINDOW_SECONDS: float = 48.0 * 3600.0
_LOOKBACK_BUFFER_SECONDS: float = 12.0 * 3600.0
_FLEET_KINDS: tuple[str, ...] = ("ATTACK", "RECYCLE", "TRANSPORT", "STATION", "SPY", "COLONIZE", "ESCAPE_FLIGHT")


def _accumulate_plan_eval_slots(
    eval_rows: Sequence[tuple[object, object]],
    *,
    latest_state: GameState | None,
    latest_planets: Mapping[int, PlanetState],
    colony_reserved: int,
) -> tuple[dict[int, dict[str, object]], dict[int, str]]:
    counts_by_pid_lim: dict[int, dict[int, list[int]]] = defaultdict(lambda: defaultdict(list))
    last_running: dict[int, tuple[int, int]] = {}
    last_any: dict[int, tuple[int, int]] = {}
    paused_skipped: dict[int, int] = defaultdict(int)
    coords_by_pid: dict[int, str] = {}

    for raw_emp, raw_cols in eval_rows:
        running = _is_running_eval_sample(raw_emp)
        cols = _parse_json_obj(raw_cols, expect_list=True)
        if not isinstance(cols, list):
            continue
        for col in cols:
            if not isinstance(col, Mapping):
                continue
            pid = to_int(col.get("planet_id"), 0)
            slots = col.get("slots")
            if pid <= 0 or not isinstance(slots, Mapping):
                continue
            norm_c = normalize_coords(str(col.get("coords") or ""))
            if norm_c:
                coords_by_pid[pid] = norm_c
            lim = to_int(slots.get("limit"), -1)
            lvl = max(0, to_int(slots.get("level"), 0))
            last_any[pid] = (lim, lvl)
            if not running:
                paused_skipped[pid] += 1
                continue
            last_running[pid] = (lim, lvl)
            if lim <= 0:
                continue
            counts_by_pid_lim[pid][lim].append(_count_non_spy_flights(slots))

    by_pid: dict[int, dict[str, object]] = {}
    for pid in sorted(set(last_any) | set(latest_planets)):
        last_lim, last_lvl = last_running.get(pid, last_any.get(pid, (-1, 0)))
        cur_lim, cur_lvl = _resolve_current_limit(
            pid,
            latest_state=latest_state,
            latest_planets=latest_planets,
            last_sample_lim=last_lim,
            last_sample_lvl=last_lvl,
        )
        counts = counts_by_pid_lim[pid].get(cur_lim, []) if cur_lim > 0 else []
        planet_obj = latest_planets.get(pid) or PlanetState(
            planet_id=pid,
            name="",
            coords=coords_by_pid.get(pid, ""),
            planet_type="normal",
            temperature=0,
            fields_used=0,
            fields_max=0,
            resources=Resources(),
            storage=Resources(),
            energy=EnergyBalance(),
        )
        usable_lim = (
            effective_non_escape_slots(cur_lim, planet_obj, state=latest_state, colony_reserved=colony_reserved)
            if cur_lim > 0
            else 0
        )
        samples = len(counts)
        sat_samples = sum(1 for c in counts if c >= usable_lim) if cur_lim > 0 else 0
        sat_share = round(sat_samples / samples, 6) if (samples >= MIN_SLOT_SAT_SAMPLES and samples > 0) else 0.0
        mean_flights = round(sum(counts) / samples, 2) if samples > 0 else 0.0
        peak_flights = max(counts) if counts else 0
        by_pid[pid] = {
            "planet_id": pid,
            "samples": samples,
            "min_samples": MIN_SLOT_SAT_SAMPLES,
            "running_samples_total": sum(len(v) for v in counts_by_pid_lim[pid].values()),
            "paused_skipped": int(paused_skipped.get(pid, 0)),
            "current_limit": cur_lim,
            "last_limit": cur_lim,
            "last_level": cur_lvl,
            "usable_limit": usable_lim,
            "sat_samples": sat_samples,
            "sat_share": sat_share,
            "mean_flights_48h": mean_flights,
            "peak_flights_48h": peak_flights,
            "peak_hi_p01_48h": peak_flights,
            "peak_total_48h": peak_flights,
            "hi_cap_samples": sat_samples,
            "total_cap_samples": sat_samples,
        }
    return by_pid, coords_by_pid


def query_slot_saturation(
    session: Session,
    *,
    now: float,
    window_hours: float = 48.0,
    upper_bound_now: bool = False,
    state: object = None,
    colony_reserved: int | None = None,
) -> dict[str, object]:
    """Measure per-planet slot saturation share on running samples at current limit and marginal yield."""
    eff_now = max(0.0, float(now))
    eff_window_h = max(0.0, float(window_hours))
    since_ts = max(0.0, eff_now - eff_window_h * 3600.0)
    latest_state, latest_planets, eff_reserved = _load_latest_state_and_reserved(
        session,
        state_override=state,
        colony_reserved_override=colony_reserved,
    )
    eval_stmt = select(PlanEvalSample.empire_json, PlanEvalSample.colonies_json).where(PlanEvalSample.ts >= since_ts)
    if upper_bound_now:
        eval_stmt = eval_stmt.where(PlanEvalSample.ts <= eff_now)
    eval_rows = list(session.execute(eval_stmt.order_by(PlanEvalSample.ts.asc(), PlanEvalSample.id.asc())).all())
    by_pid, coords_by_pid = _accumulate_plan_eval_slots(
        eval_rows,
        latest_state=latest_state,
        latest_planets=latest_planets,
        colony_reserved=eff_reserved,
    )

    act_stmt = select(
        ActionHistory.ts,
        ActionHistory.kind,
        ActionHistory.priority,
        ActionHistory.planet_id,
        ActionHistory.planet_coords,
        ActionHistory.details_json,
    ).where(
        ActionHistory.kind.in_(_FLEET_KINDS),
        ActionHistory.executed == 1,
        ActionHistory.dry_run == 0,
        ActionHistory.ts >= max(0.0, since_ts - _LOOKBACK_BUFFER_SECONDS),
    )
    if upper_bound_now:
        act_stmt = act_stmt.where(ActionHistory.ts <= eff_now)
    act_rows = session.execute(act_stmt.order_by(ActionHistory.ts.asc(), ActionHistory.id.asc())).all()
    events_by_pid, rec_rphs, atk_rphs, rec_rphs_by_pid = _collect_action_history_events(
        act_rows, since_ts, coords_by_pid
    )
    for pid in events_by_pid:
        if pid not in by_pid:
            by_pid[pid] = _build_empty_eval_entry(
                pid,
                coords=coords_by_pid.get(pid, ""),
                latest_state=latest_state,
                latest_planets=latest_planets,
                eff_reserved=eff_reserved,
            )

    marginal_rph, marginal_basis = _resolve_marginal_rph(rec_rphs, atk_rphs)
    shares_end_excl = (eff_now + 1.0) if upper_bound_now else (since_ts + eff_window_h * 3600.0 + 3600.0)
    shares = _resource_shares_48h(
        session, since_ts, use_recycled=(marginal_basis == "measured_recycle_median"), end_ts_excl=shares_end_excl
    )
    atk_marg_rph = _percentile(sorted(atk_rphs), 0.10) if atk_rphs else 0.0
    atk_shares = (
        _resource_shares_48h(session, since_ts, use_recycled=False, end_ts_excl=shares_end_excl)
        if atk_marg_rph > 0.0
        else shares
    )
    by_planet_out: dict[str, dict[str, object]] = {}
    for pid, entry in sorted(by_pid.items()):
        p_rec = rec_rphs_by_pid.get(pid, [])
        if len(p_rec) >= MIN_PLANET_MARGINAL_SAMPLES:
            p_med = float(statistics.median(p_rec))
            p_marg = min(p_med, marginal_rph) if marginal_rph > 0.0 else p_med
        else:
            p_marg = marginal_rph
        payload: dict[str, object] = {**entry, "marginal_rph": round(p_marg, 2)}
        by_planet_out[str(pid)] = payload
        if pid in coords_by_pid and coords_by_pid[pid] not in by_planet_out:
            by_planet_out[coords_by_pid[pid]] = payload

    result: dict[str, object] = {
        "window_hours": round(eff_window_h, 2),
        "min_samples": MIN_SLOT_SAT_SAMPLES,
        "colony_escape_reserved_slots": eff_reserved,
        "marginal_rph": round(marginal_rph, 2),
        "marginal_basis": marginal_basis,
        "marginal_hourly": {rk: round(marginal_rph * shares[rk], 2) for rk in RESOURCE_KEYS},
        "recycle_samples": len(rec_rphs),
        "attack_samples": len(atk_rphs),
        "by_planet": by_planet_out,
    }
    if atk_marg_rph > 0.0:
        result["attack_marginal_rph"] = round(atk_marg_rph, 2)
        result["attack_marginal_hourly"] = {rk: round(atk_marg_rph * atk_shares[rk], 2) for rk in RESOURCE_KEYS}
    return result


def query_slot_saturation_48h(
    session: Session,
    *,
    now: float,
    state: object = None,
    colony_reserved: int | None = None,
) -> dict[str, object]:
    """Measure per-planet 48h non-SPY slot saturation share vs usable limit and marginal slot yield."""
    return query_slot_saturation(
        session,
        now=now,
        window_hours=_WINDOW_SECONDS / 3600.0,
        upper_bound_now=False,
        state=state,
        colony_reserved=colony_reserved,
    )


__all__ = ["MIN_PLANET_MARGINAL_SAMPLES", "MIN_SLOT_SAT_SAMPLES", "query_slot_saturation", "query_slot_saturation_48h"]
