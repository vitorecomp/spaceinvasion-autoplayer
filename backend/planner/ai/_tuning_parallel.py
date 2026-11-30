"""Worker-process evaluation helpers for multi-core AI-Planner baseline and GA rollouts."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.planner.ai._points_valuation import POINTS_VALUATION_MODE
from backend.planner.ai._sim_types import Vec4
from backend.planner.ai.path_strategy import PathStrategy
from backend.planner.ai.simulator import EmpirePathSimulator
from backend.planner.parallel import PlannerPool, open_planner_pool, resolve_planner_workers

SimTailState = tuple[Vec4, dict[int, float | None], dict[int, float | None]]

_WORKER_SIM: EmpirePathSimulator | None = None


def init_ai_worker(simulator: EmpirePathSimulator) -> None:
    """Bind the read-only `EmpirePathSimulator` once per pool worker process."""
    global _WORKER_SIM
    _WORKER_SIM = simulator


def capture_sim_tail_state(simulator: EmpirePathSimulator) -> SimTailState:
    """Capture the trailing simulator report metadata left after a rollout for bit-exact parity."""
    return (
        simulator.price_weights,
        dict(simulator.step_offer_payback_days),
        dict(simulator.step_enabler_payback_days),
    )


def apply_sim_tail_state(simulator: EmpirePathSimulator, tail: SimTailState | None) -> None:
    """Restore trailing simulator report metadata on the coordinator simulator."""
    if tail is None:
        return
    price_weights, offer_pb, enabler_pb = tail
    simulator.set_price_weights(price_weights)
    simulator.step_offer_payback_days = dict(offer_pb)
    simulator.step_enabler_payback_days = dict(enabler_pb)


def eval_ai_strategy_worker(args: tuple[PathStrategy, bool]) -> tuple[dict[str, object], SimTailState | None]:
    """Evaluate one baseline `PathStrategy` in a worker and return the full rollout payload."""
    if _WORKER_SIM is None:
        raise RuntimeError("AI-Planner worker simulator was not initialized.")
    strategy, capture_tail = args
    run = _WORKER_SIM.run(strategy)
    return run, (capture_sim_tail_state(_WORKER_SIM) if capture_tail else None)


def _strategy_from_gene_tuple(genes: Sequence[float], revalue_every_steps: int, *, name: str = "tuned") -> PathStrategy:
    focus, critical_share, patience, speed_weight, *value_genes = (float(g) for g in genes)
    return PathStrategy(
        name,
        rule="payback",
        values="scarcity",
        focus=focus,
        critical_share=critical_share,
        patience=patience,
        speed_weight=speed_weight,
        bias=tuple(2.0**g for g in value_genes),
        revalue_every_steps=revalue_every_steps,
    )


def build_baseline_strategies(
    simulator: EmpirePathSimulator,
    cfg: Mapping[str, object],
    warm_genes: tuple[float, ...] | None,
) -> list[PathStrategy]:
    """Construct the ordered baseline strategy list evaluated ahead of optional GA tuning."""
    patience = coerce_finite_float(cfg["patience"], 0.25)
    crit_share = coerce_finite_float(cfg["critical_queue_share"], 0.9)
    speed_w, scarcity_f = coerce_finite_float(cfg["speed_weight"], 1.5), coerce_finite_float(cfg["scarcity_focus"], 1.0)
    reval = coerce_int(cfg["revalue_every_steps"], 25)
    val_label = (
        "Points"
        if simulator.valuation_mode == POINTS_VALUATION_MODE
        else ("Starbase" if simulator.valuation_mode == "starbase" else "Merchant")
    )
    strategies: list[PathStrategy] = []
    if simulator.payback_window_hours <= 0.0:
        strategies.append(PathStrategy("cheapest step first", rule="cheapest", patience=patience))
    strategies.extend(
        [
            PathStrategy(
                f"discounted payback at {val_label} values",
                rule="payback",
                values="merchant",
                critical_share=crit_share,
                patience=patience,
                speed_weight=speed_w,
                revalue_every_steps=reval,
            ),
            PathStrategy(
                "discounted payback at scarcity values",
                rule="payback",
                values="scarcity",
                focus=scarcity_f,
                critical_share=crit_share,
                patience=patience,
                speed_weight=speed_w,
                revalue_every_steps=reval,
            ),
        ]
    )
    if warm_genes is not None:
        strategies.append(_strategy_from_gene_tuple(warm_genes, reval, name="warm-start tuned strategy"))
    return strategies


def eval_ai_genes_worker(args: tuple[tuple[float, ...], int, bool]) -> tuple[dict[str, object], SimTailState | None]:
    """Evaluate one GA chromosome in a worker and return compact fitness fields + optional trailing state."""
    if _WORKER_SIM is None:
        raise RuntimeError("AI-Planner worker simulator was not initialized.")
    genes, revalue_every_steps, capture_tail = args
    run = _WORKER_SIM.run(_strategy_from_gene_tuple(genes, revalue_every_steps))
    compact: dict[str, object] = {
        "status": run["status"],
        "hours": run["hours"],
        "discounted_reward": run["discounted_reward"],
    }
    if "discounted_net_starbases" in run:
        compact["discounted_net_starbases"] = run["discounted_net_starbases"]
    return compact, (capture_sim_tail_state(_WORKER_SIM) if capture_tail else None)


@contextmanager
def open_ai_eval_pool(
    simulator: EmpirePathSimulator,
    *,
    max_workers: int | None = None,
    task_hint: int = 16,
) -> Iterator[PlannerPool | None]:
    """Open a bounded Tier-B pool initialized once with `simulator` (yields `None` in single-worker mode)."""
    workers = resolve_planner_workers(max_workers)
    eff_workers = min(workers, max(1, int(task_hint)))
    if eff_workers <= 1 or len(simulator.steps) == 0:
        yield None
        return
    with open_planner_pool(eff_workers, initializer=init_ai_worker, initargs=(simulator,)) as pool:
        yield pool


__all__ = [
    "SimTailState",
    "apply_sim_tail_state",
    "build_baseline_strategies",
    "capture_sim_tail_state",
    "eval_ai_genes_worker",
    "eval_ai_strategy_worker",
    "init_ai_worker",
    "open_ai_eval_pool",
]
