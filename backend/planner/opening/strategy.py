"""Outage-aware discrete-event opening strategy and runner atop `EmpirePathSimulator`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from backend.core import catalog
from backend.planner.ai._sim_types import Proposal, SimulatorView
from backend.planner.ai._types import PATH_NEVER
from backend.planner.ai.simulator import EmpirePathSimulator
from backend.planner.opening.problem import OpeningProblemSpec


@dataclass(frozen=True)
class OpeningPolicy:
    """Parameterized opening priority policy for replay calibration and offline search."""

    name: str
    hw_mines_pre_r4: int = 12
    hw_b7_pre_col: int = 6
    hw_b8_pre_r4: int = 3
    hw_b9_pre_col: int = 4
    hw_b10_pre_col: int = 4
    hw_mine_cap: int = 20
    hw_b4_cap: int = 10
    col_mine_bootstrap: int = 6
    col_b4_target: int = 10
    col_b7_target: int = 5
    engine_colonies: int = 0
    wave1_colonies: int = 1
    r1_pre_col: int = 0
    pre_colony_detour_research: bool = False
    patience: float = 0.45
    energy_buffer: float = 40.0


@dataclass(frozen=True)
class OpeningSimResult:
    """Summary of checkpoints and 96h state produced by an opening rollout."""

    policy_name: str
    status: str
    clock_h: float
    t_r4_8_h: float | None
    t_first_s8_launch_h: float | None
    t_planet_cap_h: float | None
    founded_count: int
    speq_per_h_end: float
    hw_levels_end: Mapping[str, int] = field(default_factory=dict)
    research_levels_end: Mapping[str, int] = field(default_factory=dict)
    negative_energy_events: int = 0


class OpeningPathStrategy:
    """`PathStrategyLike` implementation enforcing energy safety and policy priorities."""

    def __init__(self, policy: OpeningPolicy) -> None:
        self.policy = policy
        self.patience = float(policy.patience)

    def begin(self, sim: SimulatorView) -> None:
        del sim

    def review(self, sim: SimulatorView) -> tuple[float, int, bool]:
        del sim
        return (1.0, 1, True)

    def _u31_research_score(self, key: str, lvl: int, hw_b1: int) -> float:
        if key == "r2" and lvl <= 4:
            return 1.0 + lvl * 0.1
        if key == "r3" and lvl <= 5:
            return 2.0 + lvl * 0.1
        if key == "r4" and lvl <= 6:
            return 3.0 + lvl * 0.1
        if key == "r4" and lvl == 7:
            return 10.2 if hw_b1 >= 17 else 35.0
        if key == "r3" and lvl == 6:
            return 10.5 if hw_b1 >= 18 else 35.0
        if key == "r5" and lvl <= 7:
            return 11.0 + lvl * 0.1 if hw_b1 >= 18 else 36.0
        if key == "r1" and lvl <= 8:
            return 11.6 + lvl * 0.1 if hw_b1 >= 18 else 37.0
        if key == "r7" and lvl <= 4:
            return 12.2 if hw_b1 >= 19 else 38.0
        if key == "r4" and lvl == 8:
            return 12.5 if hw_b1 >= 19 else 40.0
        if key == "r1" and lvl <= 10:
            return 13.5 + lvl * 0.1
        return 25.0 + lvl

    def _clean_research_score(self, key: str, lvl: int, hw_b1: int, r4: int) -> float:
        p = self.policy
        if key == "r2" and lvl <= 1:
            return 2.0
        if key == "r3" and lvl <= 2:
            return 2.2 + lvl * 0.1
        if key == "r4" and lvl <= 8:
            if lvl >= 7 and hw_b1 < p.hw_mines_pre_r4:
                return 4.5 + lvl * 0.1
            return 2.5 + lvl * 0.25
        if r4 < 8:
            return 50.0 + lvl
        return 30.0 + lvl * 0.4

    def _score_clean_build(
        self,
        sim: EmpirePathSimulator,
        planet: int,
        key: str,
        lvl: int,
        *,
        r4: int,
        all_founded: bool,
        needs_power: Sequence[bool],
    ) -> float:
        p = self.policy
        cur_net = sim.totals[planet][6] - sim.totals[planet][7]
        if key == "b5":
            return -10.0 if (needs_power[planet] or cur_net < p.energy_buffer) else 25.0 + lvl * 0.3
        if planet == 0:
            if key in ("b1", "b2", "b3"):
                if lvl <= p.hw_mines_pre_r4:
                    return 3.0 + lvl * 0.10
                if lvl <= p.hw_mine_cap:
                    return 5.8 + (lvl - p.hw_mines_pre_r4) * 0.15 + (-0.12 if key == "b1" else 0.0)
                return 20.0 + lvl * 0.4
            if key == "b4":
                if lvl <= min(8, p.hw_mines_pre_r4):
                    return 3.1 + lvl * 0.10
                return (6.2 + (lvl - 8) * 0.16) if lvl <= p.hw_b4_cap else (20.0 + lvl * 0.4)
            if key == "b7" and lvl <= p.hw_b7_pre_col:
                return 3.5 + lvl * 0.10
            if key == "b8" and lvl <= p.hw_b8_pre_r4:
                return 3.8 + lvl * 0.10
            if key == "b9" and lvl <= p.hw_b9_pre_col:
                return 5.1 + lvl * 0.05
            if key == "b10" and lvl <= p.hw_b10_pre_col:
                return (5.3 + lvl * 0.05) if r4 >= 8 else 50.0
            return (21.0 + lvl * 0.4) if all_founded else 99.0
        if not all_founded and 1 <= planet <= p.engine_colonies:
            if key == "b7" and lvl <= 1:
                return 5.3 + lvl * 0.05
            if key == "b9" and lvl <= 4:
                return 5.4 + lvl * 0.05
            if key in ("b1", "b2", "b3") and lvl <= p.col_mine_bootstrap:
                return 5.9 + lvl * 0.15 + (-0.12 if key == "b1" else 0.0)
            if key == "b4" and lvl <= p.col_b4_target:
                return 6.3 + lvl * 0.16
            if key == "b7" and lvl <= p.col_b7_target:
                return 6.4 + lvl * 0.05
            return 99.0
        if not all_founded:
            return 99.0
        return (14.0 + lvl * 0.4) if key in ("b1", "b2", "b3", "b4", "b7") else (23.0 + lvl * 0.4)

    def _score_build(
        self,
        sim: EmpirePathSimulator,
        planet: int,
        key: str,
        lvl: int,
        *,
        r4: int,
        all_founded: bool,
        after_net: float,
        needs_power: Sequence[bool],
    ) -> float | None:
        if key != "b5" and after_net < 0.0:
            return None
        p = self.policy
        if not p.pre_colony_detour_research:
            sc = self._score_clean_build(sim, planet, key, lvl, r4=r4, all_founded=all_founded, needs_power=needs_power)
            return None if sc >= 90.0 else sc
        cur_net = sim.totals[planet][6] - sim.totals[planet][7]
        if key == "b5":
            return -10.0 if (needs_power[planet] or cur_net < p.energy_buffer) else (18.0 + lvl * 0.3)
        if planet == 0:
            if key in ("b1", "b2", "b3", "b4"):
                return (4.0 + lvl * 0.46) if lvl <= p.hw_mine_cap else (19.0 + lvl * 0.4)
            if key == "b7":
                return (4.5 + lvl * 0.35) if lvl <= p.hw_b7_pre_col else (13.4 + lvl * 0.05)
            if key == "b8" and lvl <= p.hw_b8_pre_r4:
                return 5.0 + lvl * 0.4
            if key == "b9" and lvl <= p.hw_b9_pre_col:
                return 6.0 + lvl * 0.4
            if key == "b10" and lvl <= p.hw_b10_pre_col:
                return 13.2 + (lvl * 0.05 if r4 >= 8 else 25.0)
            return 20.0 + lvl * 0.4
        if key in ("b1", "b2", "b3", "b4") and lvl <= p.col_mine_bootstrap:
            return 11.8 + lvl * 0.18
        if key == "b7" and lvl <= p.col_b7_target:
            return 12.0 + lvl * 0.18
        if key in ("b1", "b2", "b3", "b4", "b7"):
            return 14.5 + lvl * 0.5
        return 23.0 + lvl * 0.4

    def proposals(self, sim: SimulatorView, forced: bool = False) -> list[Proposal]:
        del forced
        if not isinstance(sim, EmpirePathSimulator):
            return []
        pol = self.policy
        r4 = sim.research.get("r4", 0)
        b10_hw = sim.levels[0].get("b10", 0)
        hw_b1 = sim.levels[0].get("b1", 0)
        all_founded = all(sim.founded)

        needs_power = [False] * sim.planet_count
        eligible_ids: list[int] = []
        build_nets: dict[int, float] = {}
        for st_id in range(len(sim.steps)):
            if sim.started[st_id] or not sim.is_next_of_its_chain(st_id) or sim.blockers(st_id):
                continue
            eligible_ids.append(st_id)
            if sim.kind[st_id] == "build" and sim.key[st_id] != "b5":
                p = sim.step_planet[st_id]
                after_tot = sim.changed_totals(p, {sim.key[st_id]: sim.level_to[st_id]})
                after_net = after_tot[6] - after_tot[7]
                build_nets[st_id] = after_net
                if after_net < 0.0:
                    needs_power[p] = True

        props: list[Proposal] = []
        for st_id in eligible_ids:
            k, p, key, lvl = sim.kind[st_id], sim.step_planet[st_id], sim.key[st_id], sim.level_to[st_id]
            if k == "research":
                sc = (
                    self._u31_research_score(key, lvl, hw_b1)
                    if pol.pre_colony_detour_research
                    else self._clean_research_score(key, lvl, hw_b1, r4)
                )
            elif k == "colonize":
                if r4 < 8 or b10_hw < pol.hw_b10_pre_col or sim.research.get("r1", 0) < pol.r1_pre_col:
                    continue
                if sim.levels[0].get("b9", 0) < 4:
                    continue
                if pol.pre_colony_detour_research:
                    sc = 13.7 + p * 0.02
                else:
                    sc = (5.6 if p <= pol.wave1_colonies else 9.2) + p * 0.02
            elif k == "ships" and key.startswith("s8_reroll_"):
                if r4 < 8 or b10_hw < pol.hw_b10_pre_col or sim.research.get("r1", 0) < pol.r1_pre_col:
                    continue
                if sim.levels[0].get("b9", 0) < 4:
                    continue
                col_num = int(key.rsplit("_", 1)[-1])
                if pol.pre_colony_detour_research:
                    sc = 13.85 + lvl * 0.08 + col_num * 0.01
                else:
                    sc = (5.61 if col_num <= pol.wave1_colonies else 9.21) + col_num * 0.02 + lvl * 0.002
            elif k == "build":
                maybe_sc = self._score_build(
                    sim,
                    p,
                    key,
                    lvl,
                    r4=r4,
                    all_founded=all_founded,
                    after_net=build_nets.get(st_id, 0.0),
                    needs_power=needs_power,
                )
                if maybe_sc is None:
                    continue
                sc = maybe_sc
            else:
                continue
            props.append(((sc, 0.0, st_id), st_id))
        props.sort()
        return props


def _outage_bounds(outages_rel: Sequence[tuple[float, float]], clock: float) -> tuple[float | None, float]:
    cur_end: float | None = None
    nxt_start = PATH_NEVER
    for start_h, end_h in outages_rel:
        if start_h <= clock < end_h - 1e-9:
            cur_end = end_h
            break
        if start_h > clock + 1e-9:
            nxt_start = min(nxt_start, start_h)
    return cur_end, nxt_start


def _credit_tutorial_rewards(
    sim: EmpirePathSimulator,
    claimed: set[str],
    rewards: Sequence[tuple[str, tuple[float, float, float, float]]],
) -> None:
    if not rewards:
        return
    lv0 = sim.levels[0]
    res = sim.research
    founded = sum(1 for ok in sim.founded if ok)
    ready_tags: dict[str, bool] = {
        "tut_b1": lv0.get("b1", 0) >= 1,
        "tut_b3": lv0.get("b3", 0) >= 1,
        "tut_fight": lv0.get("b9", 0) >= 1 and res.get("r4", 0) >= 1,
        "tut_spy": res.get("r7", 0) >= 2 and res.get("r4", 0) >= 3,
        "tut_colonize": founded >= 2,
        "tut_complete": founded >= 3,
    }
    for tag, bundle in rewards:
        if tag in claimed or not ready_tags.get(tag, False):
            continue
        claimed.add(tag)
        for pos in range(4):
            amt = float(bundle[pos])
            sim.planet_stock[0][pos] += amt
            sim.stock[pos] += amt


def _tally_results(
    sim: EmpirePathSimulator,
    steps: Sequence[Mapping[str, object]],
    *,
    spec: OpeningProblemSpec,
    policy: OpeningPolicy,
    status: str,
    neg_energy_count: int,
) -> OpeningSimResult:
    t0 = float(spec.start_hour)
    r4_8_h = next(
        (
            t0 + end_val
            for i, s in enumerate(steps)
            if s.get("kind") == "research"
            and s.get("key") == "r4"
            and s.get("level_to") == 8
            and (end_val := sim.end[i]) is not None
        ),
        None,
    )
    col_starts = sorted(
        t0 + st_val for i, s in enumerate(steps) if s.get("kind") == "colonize" and (st_val := sim.start[i]) is not None
    )
    col_ends = sorted(
        t0 + end_val for i, s in enumerate(steps) if s.get("kind") == "colonize" and (end_val := sim.end[i]) is not None
    )
    tot_rates = sim.rate_on
    speq_end = float(
        catalog.spice_equivalent(
            {
                "pig_iron": float(tot_rates[0]),
                "metal": float(tot_rates[1]),
                "kryptonite": float(tot_rates[2]),
                "spice": float(tot_rates[3]),
            }
        )
    )
    return OpeningSimResult(
        policy_name=policy.name,
        status=status,
        clock_h=round(t0 + sim.clock, 3),
        t_r4_8_h=round(r4_8_h, 3) if r4_8_h is not None else None,
        t_first_s8_launch_h=round(col_starts[0], 3) if col_starts else None,
        t_planet_cap_h=round(col_ends[-1], 3) if len(col_ends) == len(spec.colonies) and col_ends else None,
        founded_count=sum(1 for ok in sim.founded if ok),
        speq_per_h_end=round(speq_end, 1),
        hw_levels_end={str(k): int(v) for k, v in sim.levels[0].items()},
        research_levels_end={str(k): int(v) for k, v in sim.research.items()},
        negative_energy_events=neg_energy_count,
    )


def run_opening_simulation(
    sim: EmpirePathSimulator,
    problem: Mapping[str, object],
    spec: OpeningProblemSpec,
    policy: OpeningPolicy,
) -> OpeningSimResult:
    """Run outage-aware opening rollout on `EmpirePathSimulator` and measure checkpoints."""
    t0 = float(spec.start_hour)
    limit = max(0.0, float(spec.horizon_hours) - t0)
    outages_rel = tuple((s - t0, e - t0) for s, e in spec.outage_windows_h if e > t0)
    sim._reset(OpeningPathStrategy(policy), limit_hours=limit)
    claimed_tutorials: set[str] = set()
    neg_energy_count = 0
    raw_steps = problem.get("steps")
    steps: list[Mapping[str, object]] = (
        [s for s in raw_steps if isinstance(s, Mapping)] if isinstance(raw_steps, Sequence) else []
    )
    status = "horizon"
    for _ in range(15_000):
        _credit_tutorial_rewards(sim, claimed_tutorials, spec.tutorial_rewards)
        cur_end, nxt_start = _outage_bounds(outages_rel, sim.clock)
        if cur_end is None and sim.clock < limit:
            sim._decide()
        if any((sim.totals[p][6] - sim.totals[p][7]) < -1e-6 for p in range(sim.planet_count) if sim.founded[p]):
            neg_energy_count += 1
        if sim.unstarted_targets == 0 and not sim.heap:
            status = "reached"
            break
        if sim.clock >= limit:
            status = "horizon"
            break
        elapsed, until_done, until_transit = sim._engine.next_event_step(sim)
        cap = (cur_end - sim.clock) if cur_end is not None else (nxt_start - sim.clock)
        step = min(elapsed, cap, limit - sim.clock)
        if step >= PATH_NEVER or step < 0.0:
            break
        sim._engine.advance(
            sim,
            step,
            ends_a_step=(step == until_done and bool(sim.heap)),
            ends_a_transit=(step == until_transit and bool(sim._transport.transit_heap)),
        )
    return _tally_results(sim, steps, spec=spec, policy=policy, status=status, neg_energy_count=neg_energy_count)
