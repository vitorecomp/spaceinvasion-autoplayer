"""Plan evaluation sample: a compact, storable picture of what the live plan is doing right now.

A sample answers, per colony and for the empire, the questions a plan is judged on afterwards: is the
builder busy and if not what it waits for, how much sits in the warehouses and how much mine output a
full warehouse throws away, what the next steps cost against what the empire holds, how much of the
furnace capacity runs, which plan rules have actions in the plan, and where the fleet is (the fleet part
lives in `plan_eval_fleet`). The function is pure: the bridge passes the state and the plan it already
computed and stores the result.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.combat.points import estimate_planet_hourly_economy
from backend.combat.slot_yardstick import summarize_slot_yardstick
from backend.core.alien_status import summarize_alien_for_plan_eval
from backend.core.catalog import mine_production_per_hour
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.config import StrategyConfig
from backend.core.event_rules import summarize_event_rubble
from backend.core.model import GameState, PlanetState, PlannedAction, Resources, normalize_planet_type
from backend.planner._plan_eval_rubble import summarize_rubble_harvest
from backend.planner.heuristics._hub_convoy import summarize_hub_convoy
from backend.planner.heuristics._hub_lender import summarize_hub_lender
from backend.planner.heuristics._raid_cargo import summarize_raid_cargo
from backend.planner.plan_eval_fleet import (
    colony_slot_use,
    fleets_by_origin,
    summarize_escape_reserve_stations,
    summarize_fleet,
    summarize_fleet_actions,
)
from backend.planner.provenance import classify_plan_reason
from backend.planner.starbase_program import summarize_starbase_shipyards, summarize_starbases

RESOURCE_KEYS: tuple[str, ...] = ("pig_iron", "metal", "kryptonite", "spice")

# Live measurement on 28 Nov 2026 (n=715 hub Spice, n=345/152 colony Spice, n=96/49 colony Kryptonite,
# n=49 colony Pig iron above-cap snapshot pairs: p25 = median = p75 = 0): a mine yields 0 once its
# warehouse is full, so 100% of nominal output is lost while stock stays at or above the cap.
STORAGE_FULL_RATIO: float = 0.99
STORAGE_FULL_LOST_SHARE: float = 1.0

_BUILDER_LANE_KINDS: frozenset[str] = frozenset({"BUILD", "WAIT_RESOURCES", "DEMOLISH_BUILDING"})
_MAX_REASON_LEN: int = 160
_MAX_LABEL_LEN: int = 80
_RATE_KEYS: dict[str, str] = {
    "pig_iron": "pig_iron_per_hr",
    "metal": "metal_per_hr",
    "kryptonite": "kryptonite_per_hr",
    "spice": "spice_per_hr",
}
_GROSS_RATE_KEYS: dict[str, str] = {**_RATE_KEYS, "pig_iron": "pig_iron_gross_per_hr"}


def _res_dict(res: Resources | None) -> dict[str, int]:
    if res is None:
        return dict.fromkeys(RESOURCE_KEYS, 0)
    return {
        "pig_iron": max(0, coerce_int(res.pig_iron, 0)),
        "metal": max(0, coerce_int(res.metal, 0)),
        "kryptonite": max(0, coerce_int(res.kryptonite, 0)),
        "spice": max(0, coerce_int(res.spice, 0)),
    }


def _add_into(total: dict[str, float], part: Mapping[str, float | int]) -> None:
    for key in RESOURCE_KEYS:
        total[key] = total.get(key, 0.0) + float(part.get(key, 0) or 0)


def _rounded(values: Mapping[str, float]) -> dict[str, int]:
    return {key: round(values.get(key, 0.0)) for key in RESOURCE_KEYS}


def _colony_economy(state: GameState, planet: PlanetState) -> tuple[dict[str, float], dict[str, float], float, int]:
    """Return `(net rate, lost to full warehouses, furnace capacity, furnace %)` per hour for one colony."""
    econ = estimate_planet_hourly_economy(state, planet)
    rate = {key: coerce_finite_float(econ.get(src), 0.0) or 0.0 for key, src in _RATE_KEYS.items()}
    gross = {key: coerce_finite_float(econ.get(src), 0.0) or 0.0 for key, src in _GROSS_RATE_KEYS.items()}
    stock = _res_dict(planet.resources)
    caps = _res_dict(planet.storage)
    lost = {
        key: (
            max(0.0, gross[key]) * STORAGE_FULL_LOST_SHARE
            if caps[key] > 0 and stock[key] >= caps[key] * STORAGE_FULL_RATIO
            else 0.0
        )
        for key in RESOURCE_KEYS
    }
    factor = (coerce_finite_float(econ.get("speedup_factor"), 1.0) or 1.0) * (
        coerce_finite_float(econ.get("prod_ratio"), 1.0) or 1.0
    )
    capacity = mine_production_per_hour(2, planet.building_level(2)) * factor
    return rate, lost, max(0.0, capacity), coerce_int(econ.get("blast_furnace_pct"), 100)


def _next_step(actions: Sequence[PlannedAction], planet_id: int) -> dict[str, object] | None:
    """Describe the first building-lane action the plan holds for `planet_id`."""
    for act in actions:
        if act.kind not in _BUILDER_LANE_KINDS or int(act.planet_id) != planet_id:
            continue
        tag, seq = classify_plan_reason(act.kind, act.reason, manual_queue_id=act.manual_queue_id)
        return {
            "kind": act.kind,
            "target_id": act.target_id,
            "target_level": act.target_level,
            "label": str(act.target_name or "")[:_MAX_LABEL_LEN],
            "tag": tag,
            "seq": seq,
            "executable": bool(act.executable_now),
            "cost": _res_dict(act.cost),
            "missing": _res_dict(act.missing),
        }
    return None


def _colony_row(
    state: GameState,
    planet: PlanetState,
    actions: Sequence[PlannedAction],
    diag_row: Mapping[str, object],
    inbound: Resources | None,
    slots: Mapping[str, object],
) -> tuple[dict[str, object], dict[str, float], dict[str, float], float, int]:
    rate, lost, capacity, furnace_pct = _colony_economy(state, planet)
    stock = _res_dict(planet.resources)
    caps = _res_dict(planet.storage)
    pid = int(planet.planet_id)
    row: dict[str, object] = {
        "planet_id": pid,
        "coords": str(planet.coords or ""),
        "state": str(diag_row.get("state") or ""),
        "reason": str(diag_row.get("reason") or "")[:_MAX_REASON_LEN],
        "idle_affordable": bool(diag_row.get("idle_with_affordable_target_step", False)),
        "stock": stock,
        "storage": caps,
        "full": [key for key in RESOURCE_KEYS if lost[key] > 0.0],
        "rate": _rounded(rate),
        "lost": _rounded(lost),
        "inbound": _res_dict(inbound),
        "b2_level": planet.building_level(2),
        "b2_pct": furnace_pct,
        "furnace_capacity": round(capacity),
        "energy_net": coerce_int(planet.energy.produced, 0) - coerce_int(planet.energy.used, 0),
        "next": _next_step(actions, pid),
        "ships": {str(k): int(v) for k, v in sorted(planet.ships.items()) if coerce_int(v, 0) > 0},
        "slots": dict(slots),
    }
    return row, rate, lost, capacity, furnace_pct


def count_actions_by_rule(actions: Sequence[PlannedAction]) -> dict[str, object]:
    """Count the plan's actions by planner rule and by kind, and how many of each can start now."""
    by_tag: dict[str, dict[str, int]] = {}
    by_kind: dict[str, dict[str, int]] = {}
    ready = 0
    for act in actions:
        tag, _seq = classify_plan_reason(act.kind, act.reason, manual_queue_id=act.manual_queue_id)
        is_ready = 1 if act.executable_now else 0
        ready += is_ready
        for bucket, key in ((by_tag, tag), (by_kind, str(act.kind))):
            cell = bucket.setdefault(key, {"n": 0, "ready": 0})
            cell["n"] += 1
            cell["ready"] += is_ready
    return {"n": len(actions), "ready": ready, "by_tag": by_tag, "by_kind": by_kind}


def _binding_resource(held: Mapping[str, float], needed: Mapping[str, float]) -> str:
    """Name the resource the next steps are shortest of, or `""` when the empire holds enough of each."""
    worst_key, worst_ratio = "", 1.0
    for key in RESOURCE_KEYS:
        need = needed.get(key, 0.0)
        if need <= 0.0:
            continue
        ratio = held.get(key, 0.0) / need
        if ratio < worst_ratio:
            worst_key, worst_ratio = key, ratio
    return worst_key


def _diag_rows_by_pid(diagnosis: Mapping[str, object] | None) -> dict[int, Mapping[str, object]]:
    raw = diagnosis.get("colonies") if isinstance(diagnosis, Mapping) else None
    out: dict[int, Mapping[str, object]] = {}
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        for item in raw:
            if isinstance(item, Mapping):
                out[coerce_int(item.get("planet_id"), 0)] = item
    return out


def _summarize_payback_for_plan_eval(plan_result: Mapping[str, object] | None) -> dict[str, object]:
    summary = plan_result.get("summary") if isinstance(plan_result, Mapping) else None
    if not isinstance(summary, Mapping):
        return {"prices": None, "potential_starbases_per_day": None, "payback": None}
    prices = summary.get("prices")
    pb = summary.get("payback")
    pot = summary.get("potential_starbases_per_day")
    return {
        "prices": dict(prices) if isinstance(prices, Mapping) else None,
        "potential_starbases_per_day": coerce_finite_float(pot, 0.0) if pot is not None else None,
        "payback": dict(pb) if isinstance(pb, Mapping) else None,
    }


def _accumulate_colony_totals(
    state: GameState,
    planets: Sequence[PlanetState],
    actions: Sequence[PlannedAction],
    diag_rows: Mapping[int, Mapping[str, object]],
    inbound_map: Mapping[int, Resources],
    slot_limits: Mapping[int, int],
) -> tuple[list[dict[str, object]], dict[str, dict[str, float]], float, float, int, int]:
    by_origin = fleets_by_origin(state)
    sums: dict[str, dict[str, float]] = {
        name: dict.fromkeys(RESOURCE_KEYS, 0.0)
        for name in ("stock", "storage", "inbound", "rate", "lost", "next_cost", "next_missing")
    }
    colonies: list[dict[str, object]] = []
    capacity_total = capacity_on = 0.0
    furnaces = furnaces_on = 0
    for planet in planets:
        pid = int(planet.planet_id)
        row, rate, lost, capacity, furnace_pct = _colony_row(
            state,
            planet,
            actions,
            diag_rows.get(pid, {}),
            inbound_map.get(pid),
            colony_slot_use(planet, by_origin, slot_limits.get(pid)),
        )
        colonies.append(row)
        _add_into(sums["stock"], _res_dict(planet.resources))
        _add_into(sums["storage"], _res_dict(planet.storage))
        _add_into(sums["inbound"], _res_dict(inbound_map.get(pid)))
        _add_into(sums["rate"], rate)
        _add_into(sums["lost"], lost)
        nxt = row["next"]
        if isinstance(nxt, Mapping):
            for dest, src in (("next_cost", "cost"), ("next_missing", "missing")):
                if isinstance(part := nxt.get(src), Mapping):
                    _add_into(sums[dest], {k: coerce_int(part.get(k), 0) for k in RESOURCE_KEYS})
        capacity_total += capacity
        capacity_on += capacity * max(0, min(100, furnace_pct)) / 100.0
        if planet.building_level(2) > 0:
            furnaces += 1
            furnaces_on += 1 if furnace_pct > 0 else 0
    return colonies, sums, capacity_total, capacity_on, furnaces, furnaces_on


def build_plan_eval_sample(
    state: GameState,
    actions: Sequence[PlannedAction],
    *,
    diagnosis: Mapping[str, object] | None = None,
    inbound_cargo_by_planet: Mapping[int, Resources] | None = None,
    active_builders: int = 0,
    fleet_slot_limits: Mapping[int, int] | None = None,
    config: StrategyConfig | None = None,
    now_ts: float | None = None,
    alien_status: Mapping[str, object] | None = None,
    plan_result: Mapping[str, object] | None = None,
    debris_query_stats: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Build one plan evaluation sample: `totals` (typed columns), `empire` and `colonies` (JSON).

    `fleet_slot_limits` maps a planet id to the fleet slots the bridge enforces on it.
    """
    planets = [p for p in state.planets if normalize_planet_type(p) == "normal"]
    slot_limits = fleet_slot_limits or {}
    colonies, sums, capacity_total, capacity_on, furnaces, furnaces_on = _accumulate_colony_totals(
        state,
        planets,
        actions,
        _diag_rows_by_pid(diagnosis),
        inbound_cargo_by_planet or {},
        slot_limits,
    )

    held = {key: sums["stock"][key] + sums["inbound"][key] for key in RESOURCE_KEYS}
    spare = {key: held[key] - sums["next_cost"][key] for key in RESOURCE_KEYS}
    counts_raw = diagnosis.get("counts") if isinstance(diagnosis, Mapping) else None
    idle_counts = (
        {str(k): max(0, coerce_int(v, 0)) for k, v in counts_raw.items()} if isinstance(counts_raw, Mapping) else {}
    )
    idle_affordable = sum(1 for row in colonies if row["idle_affordable"])
    empire: dict[str, object] = {
        **{name: _rounded(vals) for name, vals in sums.items()},
        "spare": _rounded(spare),
        "binding": _binding_resource(held, sums["next_cost"]),
        "furnace": {
            "capacity": round(capacity_total),
            "on": round(capacity_on),
            "count": furnaces,
            "count_on": furnaces_on,
        },
        "idle": {
            "counts": idle_counts,
            "idle_with_affordable": idle_affordable,
            "ready_not_started": idle_counts.get("ready_not_started", 0),
        },
        "actions": count_actions_by_rule(actions),
        "fleet": summarize_fleet(state, planets),
        "fleet_actions": summarize_fleet_actions(actions),
        "raid_cargo": summarize_raid_cargo(state, config, now_ts=now_ts),
        "hub_convoy": summarize_hub_convoy(state, config, actions=actions, now_ts=now_ts),
        "hub_lender": summarize_hub_lender(state, config, actions=actions, now_ts=now_ts),
        "slot_yardstick": summarize_slot_yardstick(state, config, fleet_slot_limits=slot_limits).empire.to_dict(),
        "event_rubble": summarize_event_rubble(state, config, now_ts=now_ts),
        "escape_reserve": {"station": summarize_escape_reserve_stations(actions)},
        "rubble_harvest": summarize_rubble_harvest(
            state,
            config,
            actions=actions,
            fleet_slot_limits_map=slot_limits,
            debris_query_stats=debris_query_stats,
            now_ts=now_ts,
        ),
        "starbases": summarize_starbases(state, config, now_ts=now_ts),
        "starbase_shipyards": summarize_starbase_shipyards(state, config, existing_plan=actions),
        "alien": summarize_alien_for_plan_eval(alien_status, now_ts=now_ts),
        **_summarize_payback_for_plan_eval(plan_result),
    }
    totals: dict[str, object] = {
        "total_colonies": len(planets),
        "active_builders": max(0, int(active_builders)),
        "idle_with_affordable": idle_affordable,
        "furnaces_on": furnaces_on,
        "furnace_capacity_per_hour": round(capacity_total, 1),
        "metal_per_hour": round(sums["rate"]["metal"], 1),
        "stock_total": round(sum(sums["stock"].values()), 1),
        "lost_per_hour": round(sum(sums["lost"].values()), 1),
    }
    return {"totals": totals, "empire": empire, "colonies": colonies}


__all__ = [
    "RESOURCE_KEYS",
    "STORAGE_FULL_LOST_SHARE",
    "STORAGE_FULL_RATIO",
    "build_plan_eval_sample",
    "count_actions_by_rule",
    "summarize_fleet",
]
