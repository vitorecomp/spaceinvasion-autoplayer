"""Manual planet pin clamping, prerequisite propagation, and minimum-design diagnostics."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence

from backend.core import catalog as game_data
from backend.core.coercion import coerce_int, coerce_optional_int
from backend.core.model import is_building_allowed_on_planet_type
from backend.planner.config_optimizer._protocols import as_float_dict, as_int_dict, as_str_dict, map_int
from backend.planner.config_optimizer.catalog_math import building_cost_map, full_cost, warehouse_level_for
from backend.planner.config_optimizer.constants import RESOURCE_KEYS, WAREHOUSE_KEYS
from backend.planner.config_optimizer.tech_graph import same_planet_building_requirements


def _hard_planet_floors(
    plan: Mapping[str, object],
    fixed_levels: Mapping[str, int],
    min_levels: Mapping[str, int],
    wh_mins: Mapping[str, int],
    opt_set: frozenset[str],
    *,
    allow_demolition: bool,
) -> dict[str, int]:
    """Compute hard non-reducible per-building floors from built, reserved, fixed, and warehouse minimums."""
    built = as_int_dict(plan.get("built_levels"))
    reserved = as_int_dict(plan.get("reserved_floors"))
    floors: dict[str, int] = {}
    for fk, flvl in fixed_levels.items():
        if allow_demolition and fk == "b6":
            floors[fk] = max(int(flvl), int(reserved.get(fk, 0)))
        else:
            floors[fk] = max(int(flvl), int(built.get(fk, 0)), int(reserved.get(fk, 0)))
    for ok in opt_set:
        built_floor = 0 if allow_demolition else int(built.get(ok, 0))
        floors[ok] = max(int(min_levels.get(ok, 0)), built_floor, int(reserved.get(ok, 0)))
    for wk in WAREHOUSE_KEYS:
        floors[wk] = max(int(wh_mins.get(wk, 0)), int(built.get(wk, 0)), int(reserved.get(wk, 0)))
    return floors


def _propagate_prereq_floors(targets: dict[str, int], floors: dict[str, int]) -> None:
    """Propagate same-planet prerequisites (e.g. ``b18>=1 -> b17>=2 -> b7>=12``) into targets and floors."""
    for _ in range(3):
        changed = False
        for bk, lvl in list(targets.items()):
            if lvl <= 0:
                continue
            for req_bk, req_lvl in same_planet_building_requirements(bk, lvl).items():
                if req_bk == bk:
                    continue
                if targets.get(req_bk, 0) < req_lvl:
                    targets[req_bk] = req_lvl
                    changed = True
                if floors.get(req_bk, 0) < req_lvl:
                    floors[req_bk] = req_lvl
                    changed = True
        if not changed:
            break


def _prereq_min_for_targets(targets: Mapping[str, int]) -> dict[str, int]:
    """Return the minimum level required for each building to satisfy prerequisites of ``targets``."""
    req: dict[str, int] = {}
    for bk, lvl in targets.items():
        if lvl <= 0:
            continue
        for req_bk, req_lvl in same_planet_building_requirements(bk, lvl).items():
            if req_bk != bk:
                req[req_bk] = max(req.get(req_bk, 0), int(req_lvl))
    return req


def _required_warehouses_for_targets(
    targets: Mapping[str, int],
    built: Mapping[str, int],
    floors: Mapping[str, int],
    cap_needed: Mapping[str, float],
) -> dict[str, int]:
    """Compute minimum warehouse levels required to pay for ``targets`` above ``built`` plus fixed capacity."""
    max_cost = [float(cap_needed.get(res, 0.0)) for res in RESOURCE_KEYS]
    for bk, tgt_lvl in targets.items():
        if bk in WAREHOUSE_KEYS or not bk.startswith("b"):
            continue
        cur_lvl = int(built.get(bk, 0))
        if tgt_lvl <= cur_lvl:
            continue
        bid = int(bk[1:])
        for lvl in range(cur_lvl + 1, tgt_lvl + 1):
            c = full_cost(building_cost_map(bid, lvl))
            for idx, res in enumerate(RESOURCE_KEYS):
                val = float(c[res])
                if val > max_cost[idx]:
                    max_cost[idx] = val
    return {
        wk: max(int(floors.get(wk, 0)), int(targets.get(wk, 0)), int(warehouse_level_for(max_cost[idx])))
        for idx, wk in enumerate(WAREHOUSE_KEYS)
    }


def _trim_planet_pin_slack(
    targets: dict[str, int],
    floors: Mapping[str, int],
    built: Mapping[str, int],
    cap_needed: Mapping[str, float],
    *,
    fields_max: int,
    opt_set: frozenset[str],
    fixed_keys: frozenset[str],
) -> None:
    """Trim ONLY non-floor slack when clamped floors + required warehouses push a pin past ``fields_max``."""
    wh_set = frozenset(WAREHOUSE_KEYS)
    # Trim optimized slack first (also lowers upgrade warehouse needs), then warehouse slack, then fixed slack.
    while True:
        eff_wh = _required_warehouses_for_targets(targets, built, floors, cap_needed)
        non_wh_fields = sum(lvl for bk, lvl in targets.items() if bk not in wh_set)
        if non_wh_fields + sum(eff_wh.values()) <= fields_max:
            break
        prereq_mins = _prereq_min_for_targets(targets)
        best_key: str | None = None
        best_score: tuple[int, int, str] | None = None
        for bk, lvl in targets.items():
            hard_min = max(int(floors.get(bk, 0)), int(prereq_mins.get(bk, 0)))
            slack = lvl - hard_min
            if slack <= 0:
                continue
            group = 2 if bk in opt_set else (1 if bk in wh_set else (0 if bk in fixed_keys else -1))
            if group < 0:
                continue
            score = (group, lvl, bk)
            if best_score is None or score > best_score:
                best_score = score
                best_key = bk
        if best_key is None:
            break
        targets[best_key] -= 1


def _apply_edited_buildings_pin(
    plan: dict[str, object],
    blds: Mapping[str, int],
    locked_buildings: Sequence[str],
    *,
    opt_set: frozenset[str],
    allow_demolition: bool,
) -> None:
    """Pin ONLY the explicitly edited buildings on ``plan`` (clamped above all hard floors)."""
    fixed_levels = as_int_dict(plan.get("fixed_levels"))
    min_levels = as_int_dict(plan.get("min_levels"))
    max_levels = as_int_dict(plan.get("max_levels"))
    wh_mins = as_int_dict(plan.get("warehouse_min_levels"))
    wh_set_by = as_str_dict(plan.get("warehouse_min_set_by"))
    floors = _hard_planet_floors(plan, fixed_levels, min_levels, wh_mins, opt_set, allow_demolition=allow_demolition)

    locked_clean: list[str] = []
    for bk in locked_buildings:
        if bk not in blds:
            continue
        lvl = max(int(floors.get(bk, 0)), int(blds[bk]))
        if bk in fixed_levels:
            fixed_levels[bk] = lvl
            locked_clean.append(bk)
        elif bk in opt_set:
            min_levels[bk] = lvl
            max_levels[bk] = lvl
            locked_clean.append(bk)
        elif bk in WAREHOUSE_KEYS:
            wh_mins[bk] = max(int(wh_mins.get(bk, 0)), lvl)
            if lvl > 0:
                wh_set_by[bk] = "manual building pin"
            locked_clean.append(bk)

    # Propagate prerequisites for all locked buildings (e.g. b18>=1 -> b17>=2, b7>=12).
    active_levels = {**fixed_levels, **min_levels, **wh_mins}
    for _ in range(3):
        changed = False
        for bk, lvl in list(active_levels.items()):
            if lvl <= 0:
                continue
            for req_bk, req_lvl in same_planet_building_requirements(bk, lvl).items():
                if req_bk == bk:
                    continue
                if req_bk in fixed_levels and fixed_levels[req_bk] < req_lvl:
                    fixed_levels[req_bk] = req_lvl
                    active_levels[req_bk] = req_lvl
                    changed = True
                elif req_bk in opt_set and min_levels.get(req_bk, 0) < req_lvl:
                    min_levels[req_bk] = req_lvl
                    max_levels[req_bk] = max(int(max_levels.get(req_bk, 0)), req_lvl)
                    active_levels[req_bk] = req_lvl
                    changed = True
                elif req_bk in WAREHOUSE_KEYS and wh_mins.get(req_bk, 0) < req_lvl:
                    wh_mins[req_bk] = req_lvl
                    active_levels[req_bk] = req_lvl
                    changed = True
        if not changed:
            break

    fixed_fields = int(sum(fixed_levels.values()))
    plan["fixed_levels"] = fixed_levels
    plan["fixed_fields"] = fixed_fields
    plan["free_fields"] = map_int(plan, "fields_max", 0) - fixed_fields
    plan["min_levels"] = min_levels
    plan["max_levels"] = max_levels
    plan["warehouse_min_levels"] = wh_mins
    plan["warehouse_min_set_by"] = wh_set_by
    plan["manual_pinned"] = bool(locked_clean)
    plan["manual_pin_scope"] = "edited_buildings"
    plan["manual_pinned_buildings"] = sorted(set(locked_clean))


def _apply_whole_planet_pin(
    plan: dict[str, object],
    blds: Mapping[str, int],
    *,
    auto_warehouses: bool,
    opt_set: frozenset[str],
    allow_demolition: bool,
) -> None:
    """Pin an entire planet while clamping above built/reserved/prereq/warehouse floors and trimming slack."""
    fixed_levels = as_int_dict(plan.get("fixed_levels"))
    min_levels = as_int_dict(plan.get("min_levels"))
    max_levels = as_int_dict(plan.get("max_levels"))
    wh_mins = as_int_dict(plan.get("warehouse_min_levels"))
    wh_set_by = as_str_dict(plan.get("warehouse_min_set_by"))
    floors = _hard_planet_floors(plan, fixed_levels, min_levels, wh_mins, opt_set, allow_demolition=allow_demolition)

    clamped: dict[str, int] = {}
    for fk in fixed_levels:
        clamped[fk] = max(floors[fk], int(blds.get(fk, 0)))
    for ok in opt_set:
        clamped[ok] = max(floors[ok], int(blds.get(ok, 0)))
    for wk in WAREHOUSE_KEYS:
        pin_wh = 0 if auto_warehouses else int(blds.get(wk, 0))
        clamped[wk] = max(floors[wk], pin_wh)

    _propagate_prereq_floors(clamped, floors)
    _trim_planet_pin_slack(
        clamped,
        floors,
        as_int_dict(plan.get("built_levels")),
        as_float_dict(plan.get("capacity_needed")),
        fields_max=map_int(plan, "fields_max", 0),
        opt_set=opt_set,
        fixed_keys=frozenset(fixed_levels),
    )

    for fk in list(fixed_levels):
        fixed_levels[fk] = clamped[fk]
    for ok in opt_set:
        min_levels[ok] = clamped[ok]
        max_levels[ok] = clamped[ok]
    for wk in WAREHOUSE_KEYS:
        if not auto_warehouses:
            wh_mins[wk] = max(int(wh_mins.get(wk, 0)), clamped[wk])
            if clamped[wk] > 0 and clamped[wk] >= int(blds.get(wk, 0)) > 0:
                wh_set_by[wk] = "manual planet config"

    fixed_fields = int(sum(fixed_levels.values()))
    plan["fixed_levels"] = fixed_levels
    plan["fixed_fields"] = fixed_fields
    plan["free_fields"] = map_int(plan, "fields_max", 0) - fixed_fields
    plan["min_levels"] = min_levels
    plan["max_levels"] = max_levels
    plan["warehouse_min_levels"] = wh_mins
    plan["warehouse_min_set_by"] = wh_set_by
    plan["manual_pinned"] = True
    plan["manual_pin_scope"] = "planet"
    plan["manual_pinned_buildings"] = []


def apply_pin_to_planet_plan(
    plan: dict[str, object],
    pin: Mapping[str, object],
    blds: Mapping[str, int],
    *,
    optimized_keys: Iterable[str],
    allow_demolition: bool = False,
) -> None:
    """Apply one normalized pin entry onto ``plan`` without ever undercutting hard floors."""
    built = as_int_dict(plan.get("built_levels"))
    fm_ov = coerce_optional_int(pin.get("fields_max_override"), None)
    if fm_ov is not None and fm_ov > 0:
        plan["fields_max"] = max(int(fm_ov), int(sum(built.values())))

    opt_set = frozenset(optimized_keys)
    raw_scope = str(pin.get("lock_scope") or "").strip().lower()
    raw_locked = pin.get("locked_buildings")
    locked_list = (
        [str(k).strip().lower() for k in raw_locked if str(k).strip()]
        if isinstance(raw_locked, (list, tuple, set, frozenset))
        else []
    )
    if raw_scope == "edited_buildings" and locked_list:
        _apply_edited_buildings_pin(plan, blds, locked_list, opt_set=opt_set, allow_demolition=allow_demolition)
    else:
        _apply_whole_planet_pin(
            plan,
            blds,
            auto_warehouses=bool(pin.get("auto_warehouses", False)),
            opt_set=opt_set,
            allow_demolition=allow_demolition,
        )


def format_overfull_planet_error(
    planet_name: str,
    fields_max: int,
    fixed_fields: int,
    min_opt_fields: int,
    wh_levels: Sequence[int],
    diag: tuple[int, Mapping[str, str], bool],
) -> str:
    """Build an actionable diagnostic ``ValueError`` when a planet's minimum design exceeds ``fields_max``."""
    built_fields, cap_needed_for, pays_for_research = diag
    wh_sum = int(sum(coerce_int(v, 0) for v in wh_levels))
    needed_total = fixed_fields + min_opt_fields + wh_sum
    over = needed_total - fields_max
    wh_parts = ", ".join(f"{wk}=L{coerce_int(lvl, 0)}" for wk, lvl in zip(WAREHOUSE_KEYS, wh_levels, strict=True))
    drivers = [f"{res}:{cap_needed_for[res]}" for res in RESOURCE_KEYS if str(cap_needed_for.get(res) or "").strip()]
    driver_txt = f"; largest cost drivers: {', '.join(drivers)}" if drivers else ""
    research_hint = (
        "lower research_percent_of_universe_max or move Research lab (b8) to a larger colony, "
        if pays_for_research
        else ""
    )
    return (
        f"Planet {planet_name} has {fields_max} fields, but its fixed/built floors, minimum levels, "
        f"and warehouses need {needed_total} (+{over} over capacity: live built={built_fields}, "
        f"fixed/misc={fixed_fields}, min optimized={min_opt_fields}, warehouses={wh_sum} [{wh_parts}]{driver_txt}). "
        f"Remedies: {research_hint}use horizon_years to bound targets, lower misc_building_levels, "
        "min_warehouse_level, central_planet_min_warehouse_level, or warehouse_hours_of_production "
        "(or set allow_demolition=True)."
    )


def extract_plan_diagnostics(
    planet_plans: Sequence[Mapping[str, object]],
) -> list[tuple[int, dict[str, str], bool]]:
    """Extract compact per-planet diagnostic tuples ``(built_fields, capacity_needed_for, pays_for_research)``."""
    return [
        (
            int(sum(as_int_dict(p["built_levels"]).values())),
            as_str_dict(p.get("capacity_needed_for")),
            bool(p.get("pays_for_research", False)),
        )
        for p in planet_plans
    ]


def determine_edited_pin_keys(
    explicit_keys: Iterable[str],
    baseline_map: Mapping[str, int],
    merged_map: Mapping[str, int],
) -> list[str]:
    """Choose which building keys should be locked for an edited-buildings pin (partial dict vs full UI dump)."""
    valid_normal = {
        f"b{int(bid)}" for bid in game_data.BUILDING_BY_ID if is_building_allowed_on_planet_type("normal", int(bid))
    }
    clean_explicit = {str(k).strip().lower() for k in explicit_keys if str(k).strip().lower() in valid_normal}
    if not clean_explicit:
        return []
    changed = {k for k in clean_explicit if int(merged_map.get(k, 0)) != int(baseline_map.get(k, 0))}
    if len(clean_explicit) >= max(1, len(valid_normal) - 2):
        return sorted(changed)
    return sorted(clean_explicit)


__all__ = [
    "apply_pin_to_planet_plan",
    "determine_edited_pin_keys",
    "extract_plan_diagnostics",
    "format_overfull_planet_error",
]
