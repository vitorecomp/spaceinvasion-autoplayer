"""Universe 31 0-96h empirical replay verification on `EmpirePathSimulator`."""

from __future__ import annotations

from dataclasses import dataclass

from backend.planner.opening.problem import (
    OpeningColonySpec,
    OpeningProblemSpec,
    build_opening_simulator,
)
from backend.planner.opening.strategy import OpeningPolicy, OpeningSimResult, run_opening_simulation
from backend.planner.opening.u31_trace import (
    U31_BOT_START_H,
    U31_CHECKPOINTS,
    U31_COLONIES,
    U31_HORIZON_H,
    U31_HW_COORDS,
    U31_HW_END_LEVELS,
    U31_HW_FIELDS_MAX,
    U31_HW_START_LEVELS,
    U31_HW_TEMP_C,
    U31_OUTAGES_H,
    U31_RAID_INCOME_PER_H,
    U31_RES_END_LEVELS,
    U31_RES_START_LEVELS,
    U31_SPEEDUP_FACTOR,
    U31_START_STOCK,
)

U31_REPLAY_TOLERANCE: float = 0.10


@dataclass(frozen=True)
class CheckpointComparison:
    """Measured vs simulated comparison for one Universe 31 checkpoint."""

    name: str
    measured: float
    simulated: float | None
    rel_error: float
    within_10_pct: bool


@dataclass(frozen=True)
class U31ReplayReport:
    """Complete 4-checkpoint calibration report of Universe 31 0-96h replay."""

    sim_result: OpeningSimResult
    checkpoints: tuple[CheckpointComparison, ...]
    max_rel_error: float
    within_10_pct: bool

    def to_summary_dict(self) -> dict[str, object]:
        """Serialize replay checkpoints and errors into a compact JSON-friendly dict."""
        return {
            "within_10_pct": self.within_10_pct,
            "max_rel_error_pct": round(self.max_rel_error * 100.0, 2),
            "founded_count": self.sim_result.founded_count,
            "negative_energy_events": self.sim_result.negative_energy_events,
            "checkpoints": {
                c.name: {
                    "measured": c.measured,
                    "simulated": c.simulated,
                    "rel_error_pct": round(c.rel_error * 100.0, 2),
                    "within_10_pct": c.within_10_pct,
                }
                for c in self.checkpoints
            },
        }


def build_u31_replay_spec() -> OpeningProblemSpec:
    """Build the U31 2.38h-96h `OpeningProblemSpec` with real outages and observed rolls."""
    colonies = tuple(
        OpeningColonySpec(
            coords=coords,
            temperature_c=temp,
            fields_max=fmax,
            attempts=float(tries),
            target_levels=dict(lvls),
        )
        for coords, temp, fmax, tries, lvls in U31_COLONIES
    )
    return OpeningProblemSpec(
        speedup_factor=U31_SPEEDUP_FACTOR,
        start_hour=U31_BOT_START_H,
        horizon_hours=U31_HORIZON_H,
        homeworld_coords=U31_HW_COORDS,
        homeworld_temp_c=U31_HW_TEMP_C,
        homeworld_fields_max=U31_HW_FIELDS_MAX,
        homeworld_start_levels=dict(U31_HW_START_LEVELS),
        homeworld_target_levels=dict(U31_HW_END_LEVELS),
        research_start_levels=dict(U31_RES_START_LEVELS),
        research_target_levels=dict(U31_RES_END_LEVELS),
        start_stock=U31_START_STOCK,
        colonies=colonies,
        outage_windows_h=U31_OUTAGES_H,
        attack_income=dict(U31_RAID_INCOME_PER_H),
        hw_ships={"s1": 40, "s2": 20},
        colony_ships={"s1": 10},
        colony_founding_base_hours=1.0,
        wave_reroll_lag_hours=0.65,
        inter_planet_travel_hours=0.65,
    )


def build_u31_historical_policy() -> OpeningPolicy:
    """Return the OpeningPolicy matching U31's recorded build/research/colonize rules."""
    return OpeningPolicy(
        name="u31_historical_replay",
        hw_mines_pre_r4=19,
        hw_b7_pre_col=9,
        hw_b8_pre_r4=3,
        hw_b9_pre_col=4,
        hw_b10_pre_col=5,
        hw_mine_cap=19,
        col_mine_bootstrap=5,
        col_b7_target=5,
        r1_pre_col=8,
        pre_colony_detour_research=True,
        patience=0.50,
        energy_buffer=60.0,
    )


def _compare_metric(name: str, measured: float, simulated: float | None) -> CheckpointComparison:
    if simulated is None or measured <= 0.0:
        return CheckpointComparison(name, measured, simulated, 1.0, False)
    rel = abs(simulated - measured) / measured
    return CheckpointComparison(name, measured, simulated, rel, rel <= U31_REPLAY_TOLERANCE)


def run_u31_opening_replay() -> U31ReplayReport:
    """Run Universe 31's 0-96h replay against DB checkpoints and check the <=10% bar."""
    spec = build_u31_replay_spec()
    policy = build_u31_historical_policy()
    sim, problem = build_opening_simulator(spec)
    res = run_opening_simulation(sim, problem, spec, policy)

    checks = (
        _compare_metric("t_r4_8_h", U31_CHECKPOINTS["r4_8_h"], res.t_r4_8_h),
        _compare_metric("t_first_s8_launch_h", U31_CHECKPOINTS["first_s8_launch_h"], res.t_first_s8_launch_h),
        _compare_metric("t_eleven_planets_h", U31_CHECKPOINTS["eleven_planets_h"], res.t_planet_cap_h),
        _compare_metric("speq_per_h_96h", U31_CHECKPOINTS["speq_per_h_96h"], res.speq_per_h_end),
    )
    max_err = max(c.rel_error for c in checks)
    return U31ReplayReport(
        sim_result=res,
        checkpoints=checks,
        max_rel_error=max_err,
        within_10_pct=all(c.within_10_pct for c in checks),
    )
