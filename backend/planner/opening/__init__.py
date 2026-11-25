"""Deterministic 0-96h EmpirePathSimulator opening harness, U31 replay calibration, and table search."""

from __future__ import annotations

from backend.planner.opening.problem import (
    OpeningColonySpec,
    OpeningProblemSpec,
    build_opening_simulator,
)
from backend.planner.opening.replay import (
    CheckpointComparison,
    U31ReplayReport,
    run_u31_opening_replay,
)
from backend.planner.opening.search import (
    OPENING_TABLE_PATH,
    OpeningSearchCandidate,
    OpeningSearchResult,
    build_cold_start_spec,
    build_opening_table_dict,
    load_opening_table,
    search_best_opening_policy,
)
from backend.planner.opening.strategy import (
    OpeningPathStrategy,
    OpeningPolicy,
    OpeningSimResult,
    run_opening_simulation,
)
from backend.planner.opening.u31_trace import (
    U31_CHECKPOINTS,
    U31_COLONIES,
    U31_OUTAGES_H,
)

__all__ = [
    "OPENING_TABLE_PATH",
    "U31_CHECKPOINTS",
    "U31_COLONIES",
    "U31_OUTAGES_H",
    "CheckpointComparison",
    "OpeningColonySpec",
    "OpeningPathStrategy",
    "OpeningPolicy",
    "OpeningProblemSpec",
    "OpeningSearchCandidate",
    "OpeningSearchResult",
    "OpeningSimResult",
    "U31ReplayReport",
    "build_cold_start_spec",
    "build_opening_simulator",
    "build_opening_table_dict",
    "load_opening_table",
    "run_opening_simulation",
    "run_u31_opening_replay",
    "search_best_opening_policy",
]
