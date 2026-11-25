"""Offline opening policy search and deterministic `opening_table.json` generator."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
import json
from pathlib import Path

from backend.planner.opening.problem import (
    OpeningColonySpec,
    OpeningProblemSpec,
    build_opening_simulator,
)
from backend.planner.opening.replay import run_u31_opening_replay
from backend.planner.opening.strategy import OpeningPolicy, OpeningSimResult, run_opening_simulation

OPENING_TABLE_PATH: Path = Path(__file__).with_name("opening_table.json")

_DEFAULT_COLONY_TARGETS: dict[str, int] = {
    "b1": 22,
    "b2": 20,
    "b3": 20,
    "b4": 16,
    "b5": 22,
    "b7": 9,
    "b8": 1,
    "b9": 0,
    "b10": 5,
    "b11": 5,
    "b12": 4,
    "b13": 5,
    "b14": 4,
}

_DEFAULT_HW_TARGETS: dict[str, int] = {
    "b1": 24,
    "b2": 24,
    "b3": 22,
    "b4": 18,
    "b5": 26,
    "b7": 10,
    "b8": 8,
    "b9": 6,
    "b10": 8,
    "b11": 7,
    "b12": 6,
    "b13": 7,
    "b14": 5,
}

_DEFAULT_COLD_START_TUTORIAL_REWARDS: tuple[tuple[str, tuple[float, float, float, float]], ...] = (
    ("tut_b1", (5_000.0, 0.0, 0.0, 0.0)),
    ("tut_b3", (5_000.0, 0.0, 2_000.0, 0.0)),
    ("tut_fight", (10_000.0, 10_000.0, 10_000.0, 2_000.0)),
    ("tut_spy", (5_000.0, 5_000.0, 5_000.0, 5_000.0)),
    ("tut_colonize", (10_000.0, 10_000.0, 10_000.0, 10_000.0)),
    ("tut_complete", (20_000.0, 20_000.0, 20_000.0, 20_000.0)),
)


@dataclass(frozen=True)
class OpeningSearchCandidate:
    """Single evaluated `(OpeningPolicy, OpeningSimResult)` candidate."""

    policy: OpeningPolicy
    result: OpeningSimResult
    score_key: tuple[float, float, float]


@dataclass(frozen=True)
class OpeningSearchResult:
    """Offline search winner plus evaluated runner-ups."""

    max_planets: int
    best: OpeningSearchCandidate
    evaluated: tuple[OpeningSearchCandidate, ...]


def build_cold_start_spec(
    *,
    max_planets: int = 14,
    speedup_factor: float = 20.0,
    tries_per_colony: float = 4.3,
    horizon_hours: float = 96.0,
    engine_colonies: int = 3,
) -> OpeningProblemSpec:
    """Construct a clean `t = 0.0h` opening spec from an empty 230-field homeworld."""
    n_col = max(1, int(max_planets) - 1)
    yards = min(max(0, int(engine_colonies)), max(0, n_col - 1))
    temps = (5, 10, -5, 15, 0, 20, -10, 8, 3, -1, 12, 6, -3)
    colonies = tuple(
        OpeningColonySpec(
            coords=f"02:{380 + (idx // 3)}:{(idx % 6) + 5:02d}",
            temperature_c=temps[idx % len(temps)],
            fields_max=315,
            attempts=tries_per_colony,
            target_levels={**_DEFAULT_COLONY_TARGETS, "b9": 4 if idx < yards else _DEFAULT_COLONY_TARGETS["b9"]},
        )
        for idx in range(n_col)
    )
    return OpeningProblemSpec(
        speedup_factor=speedup_factor,
        start_hour=0.0,
        horizon_hours=horizon_hours,
        homeworld_coords="02:380:12",
        homeworld_temp_c=24,
        homeworld_fields_max=230,
        homeworld_start_levels={},
        homeworld_target_levels=dict(_DEFAULT_HW_TARGETS),
        research_start_levels={},
        research_target_levels={"r4": 8, "r3": 2, "r2": 1, "r1": 0, "r7": 2},
        start_stock=(1200.0, 0.0, 800.0, 0.0),
        colonies=colonies,
        outage_windows_h=(),
        attack_income={"pig_iron": 2500.0, "metal": 2500.0, "kryptonite": 2500.0, "spice": 1500.0},
        tutorial_rewards=_DEFAULT_COLD_START_TUTORIAL_REWARDS,
        hw_ships={"s1": 25, "s2": 10},
        colony_ships={"s1": 10},
        colony_founding_base_hours=1.0,
        wave_reroll_lag_hours=0.45,
        inter_planet_travel_hours=0.65,
        local_yard_start_col=yards + 2 if yards > 0 else None,
        local_yard_colonies=yards,
    )


def _candidate_policies() -> tuple[OpeningPolicy, ...]:
    out: list[OpeningPolicy] = [
        OpeningPolicy(
            name="m10_single_yard_ref",
            hw_mines_pre_r4=10,
            hw_b7_pre_col=6,
            hw_b8_pre_r4=4,
            hw_b9_pre_col=4,
            hw_b10_pre_col=4,
            hw_mine_cap=16,
            hw_b4_cap=10,
            col_mine_bootstrap=0,
            col_b4_target=0,
            col_b7_target=4,
            engine_colonies=0,
            wave1_colonies=1,
            patience=0.95,
            energy_buffer=40.0,
        )
    ]
    configs = (
        (10, 16, 13, 9, 3),
        (10, 17, 14, 10, 3),
        (10, 17, 14, 10, 4),
        (12, 16, 13, 9, 3),
        (12, 17, 14, 10, 4),
    )
    for m_pre, hw_cap, cb, cb4, w1 in configs:
        out.append(
            OpeningPolicy(
                name=f"e3_m{m_pre}_w{w1}_hw{hw_cap}_cb{cb}_{cb4}",
                hw_mines_pre_r4=m_pre,
                hw_b7_pre_col=6,
                hw_b8_pre_r4=4,
                hw_b9_pre_col=4,
                hw_b10_pre_col=4,
                hw_mine_cap=hw_cap,
                hw_b4_cap=10,
                col_mine_bootstrap=cb,
                col_b4_target=cb4,
                col_b7_target=3,
                engine_colonies=3,
                wave1_colonies=w1,
                r1_pre_col=0,
                pre_colony_detour_research=False,
                patience=0.60,
                energy_buffer=40.0,
            )
        )
    return tuple(out)


def _evaluate_candidates(
    spec: OpeningProblemSpec,
    policies: Sequence[OpeningPolicy],
) -> list[OpeningSearchCandidate]:
    evaluated: list[OpeningSearchCandidate] = []
    sim, problem = build_opening_simulator(spec)
    for policy in policies:
        res = run_opening_simulation(sim, problem, spec, policy)
        first_s8 = res.t_first_s8_launch_h if res.t_first_s8_launch_h is not None else 999.0
        cap_t = res.t_planet_cap_h if res.t_planet_cap_h is not None else 999.0
        hit_marks = 0.0 if (first_s8 <= 30.0 and cap_t <= 60.0) else 1.0
        score = (hit_marks, cap_t + first_s8 * 0.25, -res.speq_per_h_end)
        evaluated.append(OpeningSearchCandidate(policy=policy, result=res, score_key=score))
    evaluated.sort(key=lambda c: c.score_key)
    return evaluated


def search_best_opening_policy(
    *,
    max_planets: int = 14,
    speedup_factor: float = 20.0,
    tries_per_colony: float = 4.3,
) -> OpeningSearchResult:
    """Search offline parameter vectors on `EmpirePathSimulator` for fastest colonization."""
    spec = build_cold_start_spec(
        max_planets=max_planets,
        speedup_factor=speedup_factor,
        tries_per_colony=tries_per_colony,
    )
    evaluated = _evaluate_candidates(spec, _candidate_policies())
    return OpeningSearchResult(max_planets=max_planets, best=evaluated[0], evaluated=tuple(evaluated))


def _phase_steps(best_pol: OpeningPolicy) -> dict[str, list[dict[str, object]]]:
    pre_rows: tuple[tuple[str, str, int, str, str], ...] = (
        ("BUILD", "b5", 3, "homeworld", "Opening bootstrap energy"),
        ("BUILD", "b1", 3, "homeworld", "Opening Pig iron trickle"),
        ("BUILD", "b2", 3, "homeworld", "Opening Blast furnace smelting"),
        ("BUILD", "b3", 3, "homeworld", "Opening Kryptonite trickle"),
        ("BUILD", "b7", 3, "homeworld", "Opening build-speed multiplier"),
        ("BUILD", "b4", 2, "homeworld", "Opening Spice flow"),
        ("BUILD", "b1", 6, "homeworld", "Opening economy ramp"),
        ("BUILD", "b2", 6, "homeworld", "Opening Metal parity ramp"),
        ("BUILD", "b3", 6, "homeworld", "Opening Kryptonite ramp"),
        ("BUILD", "b8", 1, "homeworld", "Unlock Research lab"),
        ("RESEARCH", "r2", 1, "empire", "Weapons factory prerequisite"),
        ("RESEARCH", "r3", 2, "empire", "Rocket engine prerequisite"),
        ("BUILD", "b7", best_pol.hw_b7_pre_col, "homeworld", "Target Dev center before WF"),
        ("BUILD", "b9", 1, "homeworld", "Unlock Tutorial fight ships"),
        ("RESEARCH", "r4", 4, "empire", "Rocket engine early ramp"),
        ("BUILD", "b1", best_pol.hw_mines_pre_r4, "homeworld", "Resource base for r4->8"),
        ("BUILD", "b2", best_pol.hw_mines_pre_r4, "homeworld", "Metal smelting for r4->8"),
        ("BUILD", "b3", best_pol.hw_mines_pre_r4, "homeworld", "Kryptonite base for r4->8"),
        ("BUILD", "b4", max(6, best_pol.hw_mines_pre_r4 - 4), "homeworld", "Spice base for r4->8"),
        ("BUILD", "b8", best_pol.hw_b8_pre_r4, "homeworld", "Lab speed for r4->8"),
        ("RESEARCH", "r4", 8, "empire", "Unlock Colony ship"),
        ("BUILD", "b9", 4, "homeworld", "Unlock Colony ship hull"),
        ("BUILD", "b10", best_pol.hw_b10_pre_col, "homeworld", "Parallel colony slots"),
    )
    expand_rows: tuple[tuple[str, str, int, str, str], ...] = (
        ("BUILD", "b1", best_pol.hw_mine_cap, "homeworld", "Homeworld expansion Pig iron"),
        ("BUILD", "b2", best_pol.hw_mine_cap, "homeworld", "Homeworld expansion Metal smelting"),
        ("BUILD", "b3", best_pol.hw_mine_cap, "homeworld", "Homeworld expansion Kryptonite"),
        ("BUILD", "b4", best_pol.hw_b4_cap, "homeworld", "Homeworld expansion Spice"),
        ("BUILD", "b7", 1, "engine_colony", "Unlock early colony shipyard"),
        ("BUILD", "b9", 4, "engine_colony", "Early colony shipyard for parallel s8"),
        ("BUILD", "b1", best_pol.col_mine_bootstrap, "colony", "Colony opening Pig iron"),
        ("BUILD", "b2", best_pol.col_mine_bootstrap, "colony", "Colony opening Metal smelting"),
        ("BUILD", "b3", best_pol.col_mine_bootstrap, "colony", "Colony opening Kryptonite"),
        ("BUILD", "b4", best_pol.col_b4_target, "colony", "Colony opening Spice"),
        ("BUILD", "b7", best_pol.col_b7_target, "colony", "Colony opening build speed"),
    )
    return {
        "pre_colony": [{"kind": k, "key": key, "target": t, "scope": sc, "reason": r} for k, key, t, sc, r in pre_rows],
        "colonize_expand": [
            {"kind": k, "key": key, "target": t, "scope": sc, "reason": r} for k, key, t, sc, r in expand_rows
        ],
    }


def build_opening_table_dict() -> dict[str, object]:
    """Generate the canonical deterministic `opening_table.json` payload verified by replay."""
    replay = run_u31_opening_replay()
    search_14 = search_best_opening_policy(max_planets=14)
    best_pol = search_14.best.policy
    res_11 = _evaluate_candidates(build_cold_start_spec(max_planets=11), [best_pol])[0].result
    res_14 = search_14.best.result

    return {
        "schema_version": 1,
        "benchmark_speedup": 20.0,
        "selected_policy": {
            "name": best_pol.name,
            "hw_mines_pre_r4": best_pol.hw_mines_pre_r4,
            "hw_b7_pre_col": best_pol.hw_b7_pre_col,
            "hw_b8_pre_r4": best_pol.hw_b8_pre_r4,
            "hw_b9_pre_col": best_pol.hw_b9_pre_col,
            "hw_b10_pre_col": best_pol.hw_b10_pre_col,
            "hw_mine_cap": best_pol.hw_mine_cap,
            "hw_b4_cap": best_pol.hw_b4_cap,
            "col_mine_bootstrap": best_pol.col_mine_bootstrap,
            "col_b4_target": best_pol.col_b4_target,
            "col_b7_target": best_pol.col_b7_target,
            "engine_colonies": best_pol.engine_colonies,
            "wave1_colonies": best_pol.wave1_colonies,
        },
        "u31_replay": replay.to_summary_dict(),
        "benchmarks": {
            "eleven_planets": {
                "t_r4_8_h": res_11.t_r4_8_h,
                "t_first_s8_launch_h": res_11.t_first_s8_launch_h,
                "t_planet_cap_h": res_11.t_planet_cap_h,
                "speq_per_h_96h": res_11.speq_per_h_end,
            },
            "fourteen_planets": {
                "t_r4_8_h": res_14.t_r4_8_h,
                "t_first_s8_launch_h": res_14.t_first_s8_launch_h,
                "t_planet_cap_h": res_14.t_planet_cap_h,
                "speq_per_h_96h": res_14.speq_per_h_end,
            },
        },
        "phases": _phase_steps(best_pol),
    }


@lru_cache(maxsize=1)
def load_opening_table() -> dict[str, object]:
    """Load the checked-in static `opening_table.json` artifact."""
    parsed = json.loads(OPENING_TABLE_PATH.read_text(encoding="utf-8"))
    return parsed if isinstance(parsed, dict) else {}
