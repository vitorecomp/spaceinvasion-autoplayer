"""AI-Planner event-income-horizon payback capping helpers (slot saturation, simulator, colonies)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

from backend.core.coercion import coerce_finite_float
from backend.core.event_income_horizon import (
    cap_income_streams_for_horizon,
    event_income_horizon_factor,
    extract_event_income_windows_from_state,
)
from backend.planner.ai._end_date import effective_payback_window_hours
from backend.planner.ai._event_horizon_telemetry import (
    attach_event_income_horizon_to_telemetry,
    build_event_horizon_payload,
    resolve_ref_now,
    vec4_from_map,
)
from backend.planner.ai._sim_types import SimulatorView, Vec4

_RES4: tuple[str, str, str, str] = ("pig_iron", "metal", "kryptonite", "spice")
_ZERO4: Vec4 = (0.0, 0.0, 0.0, 0.0)


def _scale_vec4(vec: Vec4, factor: float) -> Vec4:
    return (vec[0] * factor, vec[1] * factor, vec[2] * factor, vec[3] * factor)


def _sub_nonneg4(a: Vec4, b: Vec4) -> Vec4:
    return (max(0.0, a[0] - b[0]), max(0.0, a[1] - b[1]), max(0.0, a[2] - b[2]), max(0.0, a[3] - b[3]))


def resolve_problem_event_income_horizon(
    state: object,
    telemetry: Mapping[str, object] | None,
    *,
    now_ts: float | None = None,
) -> dict[str, object] | None:
    """Resolve `event_income_horizon` payload from `telemetry`, or derive from `state.raid_stats`."""
    if isinstance(telemetry, Mapping):
        raw_eh = telemetry.get("event_income_horizon")
        if isinstance(raw_eh, Mapping) and raw_eh.get("windows"):
            return dict(raw_eh)
    ref_now = resolve_ref_now(state, now_ts)
    windows = extract_event_income_windows_from_state(state, now_ts=ref_now, lookback_hours=48.0)
    if not windows:
        return None
    tel_map: Mapping[str, object] = telemetry if isinstance(telemetry, Mapping) else {}
    return build_event_horizon_payload(tel_map, windows, state=state, ref_now=ref_now)


def resolve_slot_saturation_event_vectors(
    raw_marg_vec: Vec4,
    sat_root: Mapping[str, object],
    event_ctx: Mapping[str, object] | None,
    *,
    sat_share: float = 1.0,
) -> tuple[Vec4, Vec4, float]:
    """Split a planet's share-scaled slot-saturation marginal vector into `(base_vec, event_excess_vec, rem_hours)`."""
    if not isinstance(event_ctx, Mapping):
        return raw_marg_vec, _ZERO4, 0.0
    rec_rem_raw, raid_rem_raw = event_ctx.get("recycle_remaining_hours"), event_ctx.get("raid_remaining_hours")
    raw_sum = sum(raw_marg_vec)
    if (rec_rem_raw is None and raid_rem_raw is None) or raw_sum <= 0.0:
        return raw_marg_vec, _ZERO4, 0.0

    eff_share = max(0.0, min(1.0, coerce_finite_float(sat_share, 1.0)))
    basis = str(sat_root.get("marginal_basis") or "").strip().lower()
    base_emp = _scale_vec4(vec4_from_map(event_ctx.get("baseline_slot_income")), eff_share)
    base_emp_sum = sum(base_emp)
    if basis == "measured_recycle_median" and rec_rem_raw is not None:
        ev_rem = max(0.0, coerce_finite_float(rec_rem_raw, 0.0))
        atk_mh = _scale_vec4(vec4_from_map(sat_root.get("attack_marginal_hourly")), eff_share)
        if raid_rem_raw is None and sum(atk_mh) > 0.0 and base_emp_sum > 0.0:
            base_vec = _scale_vec4(atk_mh, min(sum(atk_mh), base_emp_sum, raw_sum) / sum(atk_mh))
        elif base_emp_sum > 0.0:
            base_vec = _scale_vec4(base_emp, min(base_emp_sum, raw_sum) / base_emp_sum)
        else:
            base_vec = _ZERO4
        return base_vec, _sub_nonneg4(raw_marg_vec, base_vec), ev_rem
    if basis == "measured_attack_p10" and raid_rem_raw is not None:
        ev_rem = max(0.0, coerce_finite_float(raid_rem_raw, 0.0))
        base_vec = _scale_vec4(raw_marg_vec, min(1.0, base_emp_sum / raw_sum)) if base_emp_sum > 0.0 else _ZERO4
        return base_vec, _sub_nonneg4(raw_marg_vec, base_vec), ev_rem
    ev_rem = max(
        0.0, max((coerce_finite_float(v, 0.0) for v in (rec_rem_raw, raid_rem_raw) if v is not None), default=0.0)
    )
    cap_base = base_emp_sum * (0.25 if basis == "none" else 1.0)
    if cap_base < raw_sum - 1e-9:
        base_vec = _scale_vec4(raw_marg_vec, cap_base / raw_sum) if cap_base > 0.0 else _ZERO4
        return base_vec, _sub_nonneg4(raw_marg_vec, base_vec), ev_rem
    return raw_marg_vec, _ZERO4, 0.0


def apply_event_horizon_to_b10_gain(
    problem: Mapping[str, object],
    planet: int,
    gained_slots: int,
    raw_vec: Vec4,
    *,
    horizon_hours: float = 0.0,
    clock_hours: float = 0.0,
    build_delay_hours: float = 0.0,
) -> Vec4:
    """Apply finite event-horizon capping to a `b10` slot-gain vector over `horizon_hours`."""
    if gained_slots <= 0:
        return _ZERO4
    psa_base = problem.get("planet_slot_attack_base")
    psa_ev = problem.get("planet_slot_attack_event")
    psa_rem = problem.get("planet_slot_event_rem_h")
    if (
        isinstance(psa_base, (list, tuple))
        and isinstance(psa_ev, (list, tuple))
        and isinstance(psa_rem, (list, tuple))
        and 0 <= planet < min(len(psa_base), len(psa_ev), len(psa_rem))
    ):
        base_v, ev_v = vec4_from_map(psa_base[planet]), vec4_from_map(psa_ev[planet])
        if sum(ev_v) <= 0.0:
            return _scale_vec4(base_v, float(gained_slots))
        factor = event_income_horizon_factor(
            remaining_hours=max(0.0, coerce_finite_float(psa_rem[planet], 0.0)),
            horizon_hours=horizon_hours,
            clock_hours=clock_hours,
            build_delay_hours=build_delay_hours,
        )
        return (
            gained_slots * (base_v[0] + ev_v[0] * factor),
            gained_slots * (base_v[1] + ev_v[1] * factor),
            gained_slots * (base_v[2] + ev_v[2] * factor),
            gained_slots * (base_v[3] + ev_v[3] * factor),
        )
    eh = problem.get("event_income_horizon")
    if isinstance(eh, Mapping) and eh.get("event_slot_streams"):
        raw_ss = eh.get("event_slot_streams")
        streams = [s for s in raw_ss if isinstance(s, Mapping)] if isinstance(raw_ss, Sequence) else []
        capped_slot = cap_income_streams_for_horizon(
            vec4_from_map(eh.get("baseline_slot_income")),
            streams,
            horizon_hours=horizon_hours,
            clock_hours=clock_hours,
            build_delay_hours=build_delay_hours,
        )
        return _scale_vec4(capped_slot, float(gained_slots))
    return raw_vec


def capped_sim_attack_inputs(
    problem: dict[str, object],
    raw_fixed: Mapping[str, float],
    raw_slot: Mapping[str, float],
    *,
    sat_enabled: bool,
    horizon_hours: float,
) -> tuple[dict[str, float], dict[str, float]]:
    """Cap simulator fixed and per-slot attack vectors over the rollout horizon when an event applies."""
    eh = problem.get("event_income_horizon")
    if not isinstance(eh, Mapping) or not eh.get("event_streams"):
        return dict(raw_fixed), dict(raw_slot)
    raw_es, raw_ss = eh.get("event_streams"), eh.get("event_slot_streams")
    streams = [s for s in raw_es if isinstance(s, Mapping)] if isinstance(raw_es, Sequence) else []
    s_streams = [s for s in raw_ss if isinstance(s, Mapping)] if isinstance(raw_ss, Sequence) else []
    capped_hl = cap_income_streams_for_horizon(
        vec4_from_map(eh.get("baseline_hourly_loot")), streams, horizon_hours=horizon_hours
    )
    capped_slot = cap_income_streams_for_horizon(
        vec4_from_map(eh.get("baseline_slot_income")), s_streams, horizon_hours=horizon_hours
    )
    if sat_enabled:
        problem["slot_saturation_fixed_attack"] = capped_hl
    fixed_out = {rk: round(capped_hl[i], 4) for i, rk in enumerate(_RES4)} if sat_enabled else dict(raw_fixed)
    return fixed_out, {rk: round(capped_slot[i], 4) for i, rk in enumerate(_RES4)}


def capped_won_loot_24h_vec(
    problem: Mapping[str, object],
    attack_telemetry: Mapping[str, object] | None,
    *,
    payback_window_hours: float,
) -> Vec4:
    """Extract and event-horizon-cap `won_loot_24h_per_hour` for cold-start Starbase prices."""
    raw_won = (
        vec4_from_map(attack_telemetry.get("won_loot_24h_per_hour"))
        if isinstance(attack_telemetry, Mapping)
        else _ZERO4
    )
    eh = problem.get("event_income_horizon")
    if not isinstance(eh, Mapping) and isinstance(attack_telemetry, Mapping):
        eh = attack_telemetry.get("event_income_horizon")
    if not isinstance(eh, Mapping) or not eh.get("won_loot_event_streams"):
        return raw_won
    raw_ws = eh.get("won_loot_event_streams")
    streams = [s for s in raw_ws if isinstance(s, Mapping)] if isinstance(raw_ws, Sequence) else []
    return cap_income_streams_for_horizon(
        vec4_from_map(eh.get("baseline_won_loot_24h_per_hour")), streams, horizon_hours=payback_window_hours
    )


def sim_effective_horizon_hours(sim: SimulatorView) -> float:
    """Return effective payback window hours for `sim` at `sim.clock` (or `horizon_hours` fallback)."""
    if sim.payback_window_hours > 0.0:
        return effective_payback_window_hours(
            sim.payback_window_hours, horizon_hours=sim.horizon_hours, clock=sim.clock, has_end_date=sim.has_end_date
        )
    return max(0.0, sim.horizon_hours - sim.clock) if sim.has_end_date else 0.0


def colony_slot_attack_vec(
    sim: SimulatorView,
    planet: int,
    levels: Mapping[str, int],
    *,
    b10_gain_fn: Callable[..., Vec4],
    build_delay_hours: float = 0.0,
) -> Vec4:
    """Return horizon-capped gross hourly slot-loot vector for a candidate colony at `levels`."""
    eff_w, fixed_cc = sim_effective_horizon_hours(sim), sim.fleet_command_center_level
    if sim.problem.get("planet_slot_attack") is not None:
        return b10_gain_fn(
            sim.problem,
            planet,
            0,
            levels.get("b10", 0),
            slot_attack=sim.slot_attack,
            fixed_cc=fixed_cc,
            horizon_hours=eff_w,
            clock_hours=sim.clock,
            build_delay_hours=build_delay_hours,
        )
    slots = 1 + (levels.get("b10", 0) if fixed_cc is None else fixed_cc)
    return apply_event_horizon_to_b10_gain(
        sim.problem,
        planet,
        slots,
        _scale_vec4(sim.slot_attack, float(slots)),
        horizon_hours=eff_w,
        clock_hours=sim.clock,
        build_delay_hours=build_delay_hours,
    )


__all__ = [
    "apply_event_horizon_to_b10_gain",
    "attach_event_income_horizon_to_telemetry",
    "capped_sim_attack_inputs",
    "capped_won_loot_24h_vec",
    "colony_slot_attack_vec",
    "resolve_problem_event_income_horizon",
    "resolve_slot_saturation_event_vectors",
    "sim_effective_horizon_hours",
]
