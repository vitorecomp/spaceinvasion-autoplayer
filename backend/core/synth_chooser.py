"""Pure Synth network node chooser and valuation math (zero browser/DB imports).

Chooses a connected extension of the active Synth graph that maximizes weighted
daily Spice-equivalent resource gain, using every free Synth point:
- Exact branch-and-bound search for up to `EXACT_SEARCH_MAX_POINTS` (10) free points.
- Greedy "best path first" heuristic beyond 10 free points (repeatedly adds the
  highest value-per-step shortest path from the active frontier to a valuable node,
  then fills any remaining points with lowest-id frontier neighbours).
- Ties break deterministically by fewer zero-value (worthless) nodes, then lower ids.
- Chosen nodes are ordered so each comes after an active or earlier-placed neighbour,
  picking higher individual value first (then lower id) because the game switches off
  the newest nodes first when points are lost.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Collection, Mapping, Sequence
import math

from backend.core.catalog import mine_production_per_hour, safe_finite_float
from backend.core.coercion import coerce_int
from backend.core.model import GameState
from backend.core.synth import ChosenSynthNode, SynthItem, SynthNode, SynthProductionPerDay, SynthState

# (spice_equivalent_divisor, scarcity_weight) per canonical resource key.
SYNTH_RESOURCE_WEIGHTS: Mapping[str, tuple[float, float]] = {
    "pig_iron": (6.0, 0.1),
    "metal": (2.5, 0.5),
    "kryptonite": (3.0, 1.0),
    "spice": (1.0, 1.0),
}

_NODE_KIND_RESOURCES: Mapping[str, tuple[str, ...]] = {
    "prod_up": ("pig_iron", "metal", "kryptonite", "spice"),
    "res1_up": ("pig_iron",),
    "res2_up": ("metal",),
    "res3_up": ("kryptonite",),
    "res4_up": ("spice",),
}

EXACT_SEARCH_MAX_POINTS: int = 10
_VAL_ROUND_DIGITS: int = 6
_VAL_PRUNE_EPS: float = 1e-6


def _coerce_production(raw: SynthProductionPerDay | Mapping[str, float]) -> dict[str, float]:
    if isinstance(raw, SynthProductionPerDay):
        return {
            "pig_iron": max(0.0, safe_finite_float(raw.pig_iron, 0.0)),
            "metal": max(0.0, safe_finite_float(raw.metal, 0.0)),
            "kryptonite": max(0.0, safe_finite_float(raw.kryptonite, 0.0)),
            "spice": max(0.0, safe_finite_float(raw.spice, 0.0)),
        }
    return {
        key: max(0.0, safe_finite_float(raw.get(key, 0.0), 0.0)) for key in ("pig_iron", "metal", "kryptonite", "spice")
    }


def _weighted_daily_prod(prod_map: Mapping[str, float]) -> dict[str, float]:
    return {
        res_key: (prod_map.get(res_key, 0.0) / divisor) * scarcity
        for res_key, (divisor, scarcity) in SYNTH_RESOURCE_WEIGHTS.items()
    }


def _rate_pct(rates: Mapping[str, object], key: str) -> float:
    val = safe_finite_float(rates.get(key, 100), 100.0)
    return max(0.0, min(100.0, float(int(val)))) / 100.0


def empire_production_per_day(state: GameState) -> SynthProductionPerDay:
    """Estimate gross daily mine/smelter production across all planets for Synth scoring."""
    researches = state.researches if isinstance(state.researches, Mapping) else {}
    mining_tech = min(100_000, max(0, coerce_int(researches.get("r1", 0), 0)))
    raw_speedup = safe_finite_float(state.speedup_factor, 1.0)
    speedup = raw_speedup if raw_speedup > 0.0 else 1.0
    hr = [0.0, 0.0, 0.0, 0.0]
    for planet in state.planets:
        e_prod, e_used = max(0, coerce_int(planet.energy.produced, 0)), max(0, coerce_int(planet.energy.used, 0))
        factor = speedup * (min(1.0, e_prod / e_used) if (e_used > 0 and e_prod < e_used) else 1.0)
        rates: Mapping[str, object] = planet.economy_rates if isinstance(planet.economy_rates, Mapping) else {}
        # res1_up boosts Pig iron mines directly; Blast furnace (b2) is NOT boosted by Mining technology (r1).
        for idx, bid in enumerate((1, 2, 3, 4)):
            base = (
                mine_production_per_hour(bid, planet.building_level(bid))
                if bid == 2
                else mine_production_per_hour(
                    bid, planet.building_level(bid), temperature=planet.temperature, mining_tech_level=mining_tech
                )
            )
            hr[idx] += round(max(0.0, safe_finite_float(base * factor * _rate_pct(rates, f"resource{bid}"), 0.0)), 1)
    return SynthProductionPerDay(*(round(v * 24.0, 2) for v in hr))


def synth_node_percent(node: SynthNode, items: Mapping[str, SynthItem]) -> float:
    """Return the freshly placed (tier 1 / grey) percentage value for `node`."""
    item = items.get(node.name)
    if item is None:
        return 0.0
    raw = item.upgrade.get("1", 0.0)
    val = float(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else 0.0
    return val if math.isfinite(val) and val > 0.0 else 0.0


def synth_node_value(
    node: SynthNode,
    items: Mapping[str, SynthItem],
    weighted_prod: Mapping[str, float],
) -> float:
    """Return weighted daily Spice-equivalent gain for placing `node` at grey tier."""
    res_keys = _NODE_KIND_RESOURCES.get(node.name)
    if not res_keys:
        return 0.0
    pct = synth_node_percent(node, items)
    if pct <= 0.0:
        return 0.0
    scale = pct / 100.0
    return sum(scale * weighted_prod.get(rk, 0.0) for rk in res_keys)


def format_synth_item_descr(item: SynthItem | None, fallback_name: str, percent: float) -> str:
    """Render a Synth item description replacing `%1` / `%2` placeholders cleanly."""
    if item is None or not item.descr:
        return fallback_name
    num_txt = str(int(percent)) if float(percent).is_integer() else f"{percent:g}"
    return item.descr.replace("%1", f"{num_txt}%").replace("%2", num_txt)


def _build_adjacency(nodes: Sequence[SynthNode]) -> tuple[dict[int, SynthNode], dict[int, set[int]]]:
    by_id: dict[int, SynthNode] = {n.id: n for n in nodes}
    adj: dict[int, set[int]] = {nid: set() for nid in by_id}
    for nid, node in by_id.items():
        for nb in (*node.parent, *node.children):
            if nb in adj and nb != nid:
                adj[nid].add(nb)
                adj[nb].add(nid)
    return by_id, adj


def _bfs_within_budget(adj: Mapping[int, set[int]], base_active: set[int], max_steps: int) -> set[int]:
    dist: dict[int, int] = {aid: 0 for aid in base_active if aid in adj}
    queue: deque[int] = deque(sorted(dist.keys()))
    while queue:
        u = queue.popleft()
        if dist[u] >= max_steps:
            continue
        for v in adj[u]:
            if v not in dist:
                dist[v] = dist[u] + 1
                queue.append(v)
    return {nid for nid, d in dist.items() if 1 <= d <= max_steps}


def _exact_choose_set(
    adj: Mapping[int, set[int]],
    values: Mapping[int, float],
    base_active: set[int],
    eligible: set[int],
    target: int,
) -> set[int]:
    pos_sorted = sorted((u for u in eligible if values[u] > 0.0), key=lambda u: (-values[u], u))
    pos_vals = [values[u] for u in pos_sorted]

    def _upper_bound(rem: int, excluded: set[int]) -> float:
        total = 0.0
        taken = 0
        for nid, val in zip(pos_sorted, pos_vals, strict=True):
            if nid not in excluded:
                total += val
                taken += 1
                if taken == rem:
                    break
        return total

    best_key: tuple[float, int, tuple[int, ...]] | None = None
    best_val: float = -1.0
    best_set: set[int] = set()

    def _dfs(
        chosen: set[int],
        cur_val: float,
        cur_worthless: int,
        frontier: set[int],
        forbidden: set[int],
    ) -> None:
        nonlocal best_key, best_val, best_set
        rem = target - len(chosen)
        if rem == 0:
            cand_key = (-round(cur_val, _VAL_ROUND_DIGITS), cur_worthless, tuple(sorted(chosen)))
            if best_key is None or cand_key < best_key:
                best_key = cand_key
                best_val = cur_val
                best_set = set(chosen)
            return
        if not frontier:
            return
        if best_key is not None:
            max_possible = cur_val + _upper_bound(rem, forbidden)
            if max_possible < best_val - _VAL_PRUNE_EPS:
                return
            if max_possible <= best_val + _VAL_PRUNE_EPS and cur_worthless > best_key[1]:
                return
        # Explore higher-value frontier nodes first so the incumbent tightens early.
        frontier_ordered = sorted(frontier, key=lambda u: (-values[u], u))
        next_forbidden = set(forbidden)
        for idx, u in enumerate(frontier_ordered):
            next_forbidden.add(u)
            next_frontier = set(frontier_ordered[idx + 1 :])
            for nb in adj[u]:
                if nb in eligible and nb not in next_forbidden:
                    next_frontier.add(nb)
            u_val = values[u]
            _dfs(
                chosen | {u},
                cur_val + u_val,
                cur_worthless + (1 if u_val <= 0.0 else 0),
                next_frontier,
                next_forbidden,
            )

    init_frontier = {v for a in base_active if a in adj for v in adj[a] if v in eligible}
    _dfs(set(), 0.0, 0, init_frontier, set(base_active))
    return best_set


def _path_rank(entry: tuple[int, float, int, tuple[int, ...]]) -> tuple[float, int, tuple[int, ...]]:
    return (-round(entry[1], _VAL_ROUND_DIGITS), entry[2], entry[3])


def _best_shortest_path(
    adj: Mapping[int, set[int]],
    values: Mapping[int, float],
    cur_active: set[int],
    rem: int,
) -> tuple[int, ...] | None:
    """Find the best shortest path (length <= `rem`) from `cur_active` to any positive-value node."""
    # Layered DP over shortest distance `1..rem`, preferring higher cumulative path value on equal length.
    best_at: dict[int, tuple[int, float, int, tuple[int, ...]]] = {}
    layer: list[int] = []
    for a in sorted(cur_active):
        for nb in sorted(adj.get(a, ())):
            if nb in cur_active:
                continue
            val = values[nb]
            cand: tuple[int, float, int, tuple[int, ...]] = (1, val, 1 if val <= 0.0 else 0, (nb,))
            prev = best_at.get(nb)
            if prev is None or _path_rank(cand) < _path_rank(prev):
                best_at[nb] = cand
                if prev is None:
                    layer.append(nb)

    for step in range(2, rem + 1):
        if not layer:
            break
        next_layer_best: dict[int, tuple[int, float, int, tuple[int, ...]]] = {}
        for u in sorted(layer):
            _, u_val, u_w, u_path = best_at[u]
            for v in sorted(adj.get(u, ())):
                if v in cur_active or v in best_at:
                    continue
                cand = (step, u_val + values[v], u_w + (1 if values[v] <= 0.0 else 0), (*u_path, v))
                prev = next_layer_best.get(v)
                if prev is None or _path_rank(cand) < _path_rank(prev):
                    next_layer_best[v] = cand
        best_at.update(next_layer_best)
        layer = list(next_layer_best.keys())

    best_score: tuple[float, float, int, int, tuple[int, ...]] | None = None
    best_path: tuple[int, ...] | None = None
    for nid, (dist, p_val, p_w, path) in best_at.items():
        if values[nid] <= 0.0 or p_val <= 0.0:
            continue
        score = (
            -round(p_val / dist, _VAL_ROUND_DIGITS),
            -round(p_val, _VAL_ROUND_DIGITS),
            p_w,
            dist,
            tuple(sorted(path)),
        )
        if best_score is None or score < best_score:
            best_score, best_path = score, path
    return best_path


def _greedy_choose_set(
    adj: Mapping[int, set[int]],
    values: Mapping[int, float],
    base_active: set[int],
    target: int,
) -> set[int]:
    """Greedy 'best path first' selector used when `free_points > EXACT_SEARCH_MAX_POINTS`."""
    chosen: set[int] = set()
    while len(chosen) < target:
        rem = target - len(chosen)
        cur_active = base_active | chosen
        path = _best_shortest_path(adj, values, cur_active, rem)
        if path is not None:
            chosen.update(path)
            continue
        frontier = sorted({nb for u in cur_active for nb in adj.get(u, ()) if nb not in cur_active})
        if not frontier:
            break
        chosen.add(frontier[0])
    return chosen


def _order_chosen_nodes(
    adj: Mapping[int, set[int]],
    values: Mapping[int, float],
    base_active: set[int],
    chosen: set[int],
) -> list[int]:
    """Order `chosen` so every node follows a neighbour, highest value first (ties: lower id)."""
    placed = set(base_active)
    remaining = set(chosen)
    ordered: list[int] = []
    while remaining:
        available = [nid for nid in remaining if any(nb in placed for nb in adj.get(nid, ()))]
        if not available:
            break
        nxt = min(available, key=lambda nid: (-round(values[nid], _VAL_ROUND_DIGITS), nid))
        ordered.append(nxt)
        placed.add(nxt)
        remaining.remove(nxt)
    return ordered


def choose_synth_nodes(
    nodes: Sequence[SynthNode],
    items: Mapping[str, SynthItem],
    active_ids: Collection[int],
    free_points: int,
    production_per_day: SynthProductionPerDay | Mapping[str, float],
    *,
    root_id: int = 0,
) -> list[ChosenSynthNode]:
    """Choose an ordered connected extension of `active_ids` spending up to `free_points`.

    Uses exact branch-and-bound search when `free_points <= 10` (`EXACT_SEARCH_MAX_POINTS`),
    and greedy best-path-first search beyond 10 free points.
    """
    if free_points <= 0 or not nodes:
        return []
    by_id, adj = _build_adjacency(nodes)
    if root_id not in by_id:
        return []
    base_active = {nid for nid in active_ids if nid in by_id}
    base_active.add(root_id)

    weighted_prod = _weighted_daily_prod(_coerce_production(production_per_day))
    values: dict[int, float] = {nid: synth_node_value(node, items, weighted_prod) for nid, node in by_id.items()}

    eligible = _bfs_within_budget(adj, base_active, free_points)
    if not eligible:
        return []
    target = min(free_points, len(eligible))

    if target <= EXACT_SEARCH_MAX_POINTS:
        chosen_set = _exact_choose_set(adj, values, base_active, eligible, target)
    else:
        chosen_set = _greedy_choose_set(adj, values, base_active, target)

    ordered_ids = _order_chosen_nodes(adj, values, base_active, chosen_set)
    out: list[ChosenSynthNode] = []
    for nid in ordered_ids:
        node = by_id[nid]
        pct = synth_node_percent(node, items)
        descr = format_synth_item_descr(items.get(node.name), node.name, pct)
        out.append(ChosenSynthNode(id=nid, name=node.name, description=descr, value=values[nid], percent=pct))
    return out


def choose_synth_nodes_for_state(
    synth_state: SynthState,
    production_per_day: SynthProductionPerDay | Mapping[str, float],
) -> list[ChosenSynthNode]:
    """Choose Synth nodes directly from a parsed `SynthState` (empty if resetting or 0 free points)."""
    if synth_state.points.deleted or synth_state.points.free <= 0:
        return []
    return choose_synth_nodes(
        synth_state.nodes,
        synth_state.items,
        synth_state.active_ids,
        synth_state.points.free,
        production_per_day,
        root_id=synth_state.root_id,
    )


__all__ = [
    "EXACT_SEARCH_MAX_POINTS",
    "SYNTH_RESOURCE_WEIGHTS",
    "choose_synth_nodes",
    "choose_synth_nodes_for_state",
    "empire_production_per_day",
    "format_synth_item_descr",
    "synth_node_percent",
    "synth_node_value",
]
