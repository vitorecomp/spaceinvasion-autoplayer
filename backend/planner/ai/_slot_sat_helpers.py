"""AI-Planner slot-saturation problem setup, simulator vector extraction, and marginal b10 gain."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.coords import normalize_coords
from backend.planner._slot_saturation import (
    extract_live_normal_by_pid,
    extract_sat_root,
    in_progress_b10_by_planet,
    is_planet_slot_saturated,
)
from backend.planner.ai._event_horizon import (
    apply_event_horizon_to_b10_gain,
    resolve_slot_saturation_event_vectors,
)
from backend.planner.ai._sim_types import Vec4, int_mapping

_RES_KEYS: tuple[str, str, str, str] = ("pig_iron", "metal", "kryptonite", "spice")
_FALLBACK_MARGINAL_SHARE: float = 0.25


def _resolve_marginal_vec4(
    pid: int,
    coords: str,
    sat_root: Mapping[str, object],
    emp_slot_vec: Vec4,
) -> Vec4:
    emp_rph = sum(emp_slot_vec)
    raw_mh = sat_root.get("marginal_hourly")
    marg_h = raw_mh if isinstance(raw_mh, Mapping) else {}
    base_vec: Vec4 = (
        max(0.0, coerce_finite_float(marg_h.get("pig_iron"), 0.0)),
        max(0.0, coerce_finite_float(marg_h.get("metal"), 0.0)),
        max(0.0, coerce_finite_float(marg_h.get("kryptonite"), 0.0)),
        max(0.0, coerce_finite_float(marg_h.get("spice"), 0.0)),
    )
    base_rph = sum(base_vec)
    if base_rph > 0.0:
        raw_bp = sat_root.get("by_planet")
        by_p: Mapping[object, object] = raw_bp if isinstance(raw_bp, Mapping) else {}
        entry = by_p.get(str(pid)) or (by_p.get(coords) if coords else None)
        p_rph = coerce_finite_float(entry.get("marginal_rph"), base_rph) if isinstance(entry, Mapping) else base_rph
        target_rph = max(0.0, p_rph if p_rph > 0.0 else base_rph)
        if emp_rph > 0.0:
            target_rph = min(target_rph, emp_rph)
        scale = target_rph / base_rph
        return (base_vec[0] * scale, base_vec[1] * scale, base_vec[2] * scale, base_vec[3] * scale)
    if emp_rph > 0.0:
        return (
            emp_slot_vec[0] * _FALLBACK_MARGINAL_SHARE,
            emp_slot_vec[1] * _FALLBACK_MARGINAL_SHARE,
            emp_slot_vec[2] * _FALLBACK_MARGINAL_SHARE,
            emp_slot_vec[3] * _FALLBACK_MARGINAL_SHARE,
        )
    return (0.0, 0.0, 0.0, 0.0)


def compute_problem_slot_saturation(
    state: object,
    attack_telemetry: Mapping[str, object] | None,
    *,
    problem_planets: Sequence[Mapping[str, object]],
    fixed_income: Mapping[str, float],
    slot_income: Mapping[str, float],
    slot_saturation_enabled: bool = True,
) -> tuple[Vec4, dict[int, Vec4], dict[int, int], dict[int, int]]:
    """Compute `(fixed_attack_vec, per_planet_marginal_vec, max_b10_by_idx, min_req_b10_by_idx)`."""
    sat_root = extract_sat_root(state, attack_telemetry)
    in_prog = in_progress_b10_by_planet(state)
    emp_slot_vec: Vec4 = (
        max(0.0, coerce_finite_float(slot_income.get("pig_iron"), 0.0)),
        max(0.0, coerce_finite_float(slot_income.get("metal"), 0.0)),
        max(0.0, coerce_finite_float(slot_income.get("kryptonite"), 0.0)),
        max(0.0, coerce_finite_float(slot_income.get("spice"), 0.0)),
    )
    fixed_vec: Vec4 = (
        max(0.0, coerce_finite_float(fixed_income.get("pig_iron"), 0.0)),
        max(0.0, coerce_finite_float(fixed_income.get("metal"), 0.0)),
        max(0.0, coerce_finite_float(fixed_income.get("kryptonite"), 0.0)),
        max(0.0, coerce_finite_float(fixed_income.get("spice"), 0.0)),
    )
    if not slot_saturation_enabled:
        return fixed_vec, {}, {}, {}

    hl = attack_telemetry.get("hourly_loot") if isinstance(attack_telemetry, Mapping) else None
    hl_applied = False
    if isinstance(hl, Mapping) and sum(emp_slot_vec) > 0.0:
        hl_vec: Vec4 = (
            max(0.0, coerce_finite_float(hl.get("pig_iron"), 0.0)),
            max(0.0, coerce_finite_float(hl.get("metal"), 0.0)),
            max(0.0, coerce_finite_float(hl.get("kryptonite"), 0.0)),
            max(0.0, coerce_finite_float(hl.get("spice"), 0.0)),
        )
        if sum(hl_vec) > 0.0:
            fixed_vec = hl_vec
            hl_applied = True
    if not hl_applied and sum(emp_slot_vec) > 0.0 and sum(fixed_vec) <= 0.0:
        start_slots = 0
        for pp in problem_planets:
            if not bool(pp.get("founded", True)):
                continue
            pid = coerce_int(pp.get("planet_id"), 0)
            cur_b10 = max(0, int_mapping(pp.get("levels")).get("b10", 0))
            start_slots += 1 + max(cur_b10, in_prog.get(pid, 0))
        if start_slots > 0:
            fixed_vec = (
                start_slots * emp_slot_vec[0],
                start_slots * emp_slot_vec[1],
                start_slots * emp_slot_vec[2],
                start_slots * emp_slot_vec[3],
            )

    live_by_pid = extract_live_normal_by_pid(state)
    marg_by_idx: dict[int, Vec4] = {}
    max_b10_by_idx: dict[int, int] = {}
    min_req_b10_by_idx: dict[int, int] = {}
    for idx, pp in enumerate(problem_planets):
        pid = coerce_int(pp.get("planet_id"), 0)
        coords = normalize_coords(str(pp.get("coords") or ""))
        cur_b10 = max(0, int_mapping(pp.get("levels")).get("b10", 0))
        eff_b10 = max(cur_b10, in_prog.get(pid, 0))
        rf_map = pp.get("reserved_floors")
        df_map = pp.get("demolish_floors")
        res_b10 = max(
            max(0, coerce_int(rf_map.get("b10"), 0)) if isinstance(rf_map, Mapping) else 0,
            max(0, coerce_int(df_map.get("b10"), 0)) if isinstance(df_map, Mapping) else 0,
        )
        req_floor_b10 = max(1, res_b10)
        min_req_b10_by_idx[idx] = req_floor_b10
        live_p = live_by_pid.get(pid)
        if live_p is None:
            marg_by_idx[idx] = (0.0, 0.0, 0.0, 0.0)
            max_b10_by_idx[idx] = eff_b10
            continue
        sat, eff_slots, peak = is_planet_slot_saturated(
            state, live_p, telemetry=attack_telemetry, sat_override=sat_root, in_prog_b10=in_prog
        )
        if sat:
            m_vec = _resolve_marginal_vec4(pid, coords, sat_root, emp_slot_vec)
            marg_by_idx[idx] = m_vec
            max_b10_by_idx[idx] = eff_b10 + 1
            if sum(m_vec) <= 0.0 and eff_slots <= 3 and peak >= eff_slots:
                min_req_b10_by_idx[idx] = max(req_floor_b10, eff_b10 + 1)
        else:
            marg_by_idx[idx] = (0.0, 0.0, 0.0, 0.0)
            max_b10_by_idx[idx] = eff_b10
    return fixed_vec, marg_by_idx, max_b10_by_idx, min_req_b10_by_idx


def build_problem_slot_saturation_payload(
    state: object,
    attack_telemetry: Mapping[str, object] | None,
    *,
    problem_planets: Sequence[dict[str, object]],
    fixed_income: Mapping[str, float] | None,
    slot_income: Mapping[str, float] | None,
    slot_saturation_enabled: bool = True,
    expand_targets: bool = False,
    event_ctx: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Build slot-saturation tables for ``build_path_problem`` and raise targets on saturated planets."""
    if not slot_saturation_enabled:
        return {"slot_saturation_enabled": False}
    sat_root = extract_sat_root(state, attack_telemetry)
    in_prog = in_progress_b10_by_planet(state)
    sat_fixed, marg_by_idx, max_b10, min_req = compute_problem_slot_saturation(
        state,
        attack_telemetry,
        problem_planets=problem_planets,
        fixed_income=fixed_income or {},
        slot_income=slot_income or {},
        slot_saturation_enabled=True,
    )
    init_b10: list[int] = []
    for idx, pp in enumerate(problem_planets):
        pid = coerce_int(pp.get("planet_id"), 0)
        cur_b10 = max(0, int_mapping(pp.get("levels")).get("b10", 0))
        init_b10.append(max(cur_b10, in_prog.get(pid, 0)))
        if expand_targets and max_b10.get(idx, 0) > cur_b10:
            tl = pp.get("target_levels")
            if isinstance(tl, dict) and coerce_int(tl.get("b10"), 0) < max_b10[idx]:
                tl["b10"] = max_b10[idx]
    n = len(problem_planets)
    raw_list = [marg_by_idx.get(i, (0.0, 0.0, 0.0, 0.0)) for i in range(n)]
    out: dict[str, object] = {
        "slot_saturation_enabled": True,
        "slot_saturation_fixed_attack": sat_fixed,
        "planet_slot_attack": raw_list,
        "planet_slot_max_b10": [max_b10.get(i, 0) for i in range(n)],
        "planet_slot_min_req_b10": [min_req.get(i, 1) for i in range(n)],
        "planet_slot_init_b10": init_b10,
    }
    if isinstance(event_ctx, Mapping) and (
        event_ctx.get("recycle_remaining_hours") is not None or event_ctx.get("raid_remaining_hours") is not None
    ):
        splits = [resolve_slot_saturation_event_vectors(v, sat_root, event_ctx) for v in raw_list]
        out["planet_slot_attack_base"] = [s[0] for s in splits]
        out["planet_slot_attack_event"] = [s[1] for s in splits]
        out["planet_slot_event_rem_h"] = [s[2] for s in splits]
    return out


def resolve_sat_fixed_attack_vec(
    problem: Mapping[str, object],
    fixed_atk: Vec4,
    slot_atk: Vec4,
    start_slots: int,
) -> Vec4:
    """Resolve baseline attack vector when slot saturation fixes empire raid loot."""
    if sum(fixed_atk) > 0.0:
        return fixed_atk
    raw_sat_f = problem.get("slot_saturation_fixed_attack")
    if isinstance(raw_sat_f, (list, tuple)) and len(raw_sat_f) >= 4:
        cand = (
            max(0.0, coerce_finite_float(raw_sat_f[0], 0.0)),
            max(0.0, coerce_finite_float(raw_sat_f[1], 0.0)),
            max(0.0, coerce_finite_float(raw_sat_f[2], 0.0)),
            max(0.0, coerce_finite_float(raw_sat_f[3], 0.0)),
        )
        if sum(cand) > 0.0 or isinstance(problem.get("event_income_horizon"), Mapping):
            return cand
    if any(x > 0.0 for x in slot_atk) and start_slots > 0:
        return (
            start_slots * slot_atk[0],
            start_slots * slot_atk[1],
            start_slots * slot_atk[2],
            start_slots * slot_atk[3],
        )
    return fixed_atk


def extract_planet_slot_tables(
    problem: Mapping[str, object],
    planet_count: int,
) -> tuple[tuple[Vec4, ...] | None, tuple[int, ...] | None, tuple[int, ...]]:
    """Extract typed `(planet_slot_attack, planet_slot_max_b10, planet_slot_init_b10)` from `problem`."""
    raw_psa = problem.get("planet_slot_attack")
    if not (isinstance(raw_psa, (list, tuple)) and len(raw_psa) == planet_count):
        return None, None, ()
    psa_list: list[Vec4] = []
    for row in raw_psa:
        if isinstance(row, (list, tuple)) and len(row) >= 4:
            psa_list.append(
                (
                    coerce_finite_float(row[0], 0.0),
                    coerce_finite_float(row[1], 0.0),
                    coerce_finite_float(row[2], 0.0),
                    coerce_finite_float(row[3], 0.0),
                )
            )
        else:
            psa_list.append((0.0, 0.0, 0.0, 0.0))
    raw_psmax = problem.get("planet_slot_max_b10")
    psmax = (
        tuple(max(0, coerce_int(x, 0)) for x in raw_psmax)
        if isinstance(raw_psmax, (list, tuple)) and len(raw_psmax) == planet_count
        else None
    )
    raw_psinit = problem.get("planet_slot_init_b10")
    psinit = (
        tuple(max(0, coerce_int(x, 0)) for x in raw_psinit)
        if isinstance(raw_psinit, (list, tuple)) and len(raw_psinit) == planet_count
        else ()
    )
    return tuple(psa_list), psmax, psinit


def b10_slot_gain_vec(
    problem: Mapping[str, object],
    planet: int,
    cur_b10: int,
    new_b10: int,
    *,
    slot_attack: Vec4,
    fixed_cc: int | None,
    horizon_hours: float = 0.0,
    clock_hours: float = 0.0,
    build_delay_hours: float = 0.0,
) -> Vec4:
    """Return hourly gross slot-loot gain for raising planet `b10` from `cur_b10` to `new_b10`."""
    if fixed_cc is not None or new_b10 <= cur_b10:
        return (0.0, 0.0, 0.0, 0.0)
    psa = problem.get("planet_slot_attack")
    psmax = problem.get("planet_slot_max_b10")
    psinit = problem.get("planet_slot_init_b10")
    if isinstance(psa, (list, tuple)) and isinstance(psmax, (list, tuple)) and isinstance(psinit, (list, tuple)):
        if 0 <= planet < len(psa) and planet < len(psmax) and planet < len(psinit):
            init_b = max(0, coerce_int(psinit[planet], 0))
            max_b = max(init_b, coerce_int(psmax[planet], 0))
            before_extra = max(0, min(cur_b10, max_b) - init_b)
            after_extra = max(0, min(new_b10, max_b) - init_b)
            gained = max(0, after_extra - before_extra)
            if gained <= 0:
                return (0.0, 0.0, 0.0, 0.0)
            raw = psa[planet]
            if isinstance(raw, (list, tuple)) and len(raw) >= 4:
                raw_vec: Vec4 = (
                    gained * coerce_finite_float(raw[0], 0.0),
                    gained * coerce_finite_float(raw[1], 0.0),
                    gained * coerce_finite_float(raw[2], 0.0),
                    gained * coerce_finite_float(raw[3], 0.0),
                )
                return apply_event_horizon_to_b10_gain(
                    problem,
                    planet,
                    gained,
                    raw_vec,
                    horizon_hours=horizon_hours,
                    clock_hours=clock_hours,
                    build_delay_hours=build_delay_hours,
                )
            return (0.0, 0.0, 0.0, 0.0)
    dl = max(0, int(new_b10) - int(cur_b10))
    raw_fb: Vec4 = (dl * slot_attack[0], dl * slot_attack[1], dl * slot_attack[2], dl * slot_attack[3])
    return apply_event_horizon_to_b10_gain(
        problem,
        planet,
        dl,
        raw_fb,
        horizon_hours=horizon_hours,
        clock_hours=clock_hours,
        build_delay_hours=build_delay_hours,
    )


def build_payback_is_econ_flags(
    problem: Mapping[str, object],
    steps: Sequence[Mapping[str, object]],
    step_planet: Sequence[int],
    step_keys: Sequence[str],
    cap_gain: Sequence[Vec4],
    gated_keys: frozenset[str],
    planet_count: int,
) -> list[bool]:
    """Return `is_economy_step` flags including slot-sat `b10` and payback-gated `b7`/`b17`."""
    raw_min_b10 = problem.get("planet_slot_min_req_b10")
    min_req_b10 = (
        [max(1, coerce_int(x, 1)) for x in raw_min_b10]
        if isinstance(raw_min_b10, (list, tuple))
        else [1] * planet_count
    )
    sat_gate = bool(problem.get("slot_saturation_enabled", False))
    accel_gate = bool(problem.get("accelerator_payback_enabled", False))
    return [
        s_k in gated_keys
        or any(x > 0.0 for x in cg)
        or (
            sat_gate
            and s_k == "b10"
            and 0 <= p_i < len(min_req_b10)
            and coerce_int(s.get("level_to"), 0) > min_req_b10[p_i]
        )
        or (accel_gate and s_k in ("b7", "b17") and not bool(s.get("is_starbase_capacity", False)))
        for s, p_i, s_k, cg in zip(steps, step_planet, step_keys, cap_gain, strict=True)
    ]


__all__ = [
    "b10_slot_gain_vec",
    "build_payback_is_econ_flags",
    "build_problem_slot_saturation_payload",
    "compute_problem_slot_saturation",
    "extract_planet_slot_tables",
    "resolve_sat_fixed_attack_vec",
]
