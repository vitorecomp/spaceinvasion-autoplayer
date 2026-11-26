"""Autonomous Alien Wave Black Hole attack and Warship buildup planner rules."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from backend.core import catalog
from backend.core.account_end import resolve_remaining_end_hours
from backend.core.alien_attack import choose_alien_attack_ships
from backend.core.alien_probe import ALIEN_PROBE_MAX_PER_DAY, class_has_ok_verdict, probes_used_last_24h
from backend.core.alien_status import (
    blocked_class_is_active,
    is_wave_window_active,
    normalize_alien_status,
    normalize_hole_block_key,
)
from backend.core.config import StrategyConfig
from backend.core.coords import galaxy_sector_distance, parse_coords
from backend.core.model import (
    GameState,
    PlanetState,
    PlannedAction,
    Resources,
    count_in_flight_fleets_for_planet,
    count_in_flight_ships_by_planet,
)
from backend.core.ship_timing import max_ship_order_quantity_before_end
from backend.core.shipyard_ledger import empire_shipyard_queue_models, simulate_planet_shipyard_queue
from backend.core.universe_profile import resolve_universe_profile
from backend.planner.heuristics._common import (
    _norm_planet_type,
    _resources_from_dict,
    _safe_strategy_float,
    _safe_strategy_int,
    _safe_strategy_str,
    _ship_offer_map,
)
from backend.planner.heuristics._raid_cargo import _max_affordable, _max_units_in_48h, _planet_next_build_reserve
from backend.planner.heuristics._raid_cargo_helpers import _resolve_now_ts
from backend.planner.heuristics._types import AI_ALIEN_FLEET_TAG, SHIP_SLUG_BY_KEY, WEAPONS_FACTORY

_WARSHIP_ID: int = 5
_WARSHIP_KEY: str = "s5"
_WARSHIP_SLUG: str = "warship"
_WARSHIP_ATTACK: int = 90
_MIN_WARSHIP_ORDER_QTY: int = 10
_NON_COLONIES: frozenset[str] = frozenset({"raid", "asteroid"})
_SHIP_NAME_BY_KEY: dict[str, str] = {}
_KEY_BY_LOWER_NAME: dict[str, str] = {}


def _ensure_ship_maps() -> None:
    if _SHIP_NAME_BY_KEY:
        return
    for skey, slug in SHIP_SLUG_BY_KEY.items():
        info = catalog.resolve_unit("ships", slug) or {}
        name = str(info.get("name") or slug.replace("-", " ").title()).strip()
        _SHIP_NAME_BY_KEY[skey] = name
        _KEY_BY_LOWER_NAME[name.lower()] = skey
        _KEY_BY_LOWER_NAME[slug.lower()] = skey


def _ship_name(ship_id: int) -> str:
    _ensure_ship_maps()
    return _SHIP_NAME_BY_KEY.get(f"s{int(ship_id)}", f"Ship {int(ship_id)}")


def _ship_attack_power(ship_key: str) -> int:
    slug = SHIP_SLUG_BY_KEY.get(ship_key, "")
    info = catalog.resolve_unit("ships", slug) or {}
    stats = info.get("stats") if isinstance(info, Mapping) else None
    if isinstance(stats, Mapping):
        return max(0, _safe_strategy_int(stats.get("attack", 0), 0))
    return 0


def _collect_owned_fleet_and_factory_busy(
    state: GameState,
    target_planet: PlanetState | None,
    *,
    now_ts: float | None = None,
) -> tuple[dict[str, int], bool]:
    """Return empire ship counts `(docked + in_flight + queued)` and whether `target_planet` shipyard is busy."""
    counts: dict[str, int] = {}
    for planet in state.planets:
        for skey, raw_cnt in (planet.ships or {}).items():
            key_s = str(skey).strip()
            if key_s:
                counts[key_s] = counts.get(key_s, 0) + max(0, _safe_strategy_int(raw_cnt, 0))

    raw_flight = count_in_flight_ships_by_planet(state)
    emp_flight = raw_flight.get("empire_in_flight") if isinstance(raw_flight, Mapping) else None
    if isinstance(emp_flight, Mapping):
        for skey, raw_cnt in emp_flight.items():
            key_s = str(skey).strip()
            if key_s:
                counts[key_s] = counts.get(key_s, 0) + max(0, _safe_strategy_int(raw_cnt, 0))

    ref_now = _resolve_now_ts(state, now_ts)
    models_by_pid, emp_unfinished = empire_shipyard_queue_models(state, now_ts=ref_now)
    for sid, qty in emp_unfinished.items():
        if qty > 0:
            skey = f"s{sid}"
            counts[skey] = counts.get(skey, 0) + qty

    factory_busy = False
    if target_planet is not None:
        t_model = models_by_pid.get(target_planet.planet_id) or simulate_planet_shipyard_queue(
            state, target_planet, now_ts=ref_now
        )
        factory_busy = bool(t_model.is_busy)

    return counts, factory_busy


def _extract_remaining_wave_ships(status: Mapping[str, object]) -> dict[int, int]:
    _ensure_ship_maps()
    out: dict[int, int] = {}
    raw_assm = status.get("assembled_ships")
    if isinstance(raw_assm, (list, tuple)):
        for row in raw_assm:
            if not isinstance(row, Mapping):
                continue
            sid = max(0, _safe_strategy_int(row.get("ship_id"), 0))
            if sid <= 0:
                name_low = _safe_strategy_str(row.get("name")).strip().lower()
                skey = _KEY_BY_LOWER_NAME.get(name_low, "")
                if skey.startswith("s") and skey[1:].isdigit():
                    sid = int(skey[1:])
            if sid > 0:
                out[sid] = max(0, _safe_strategy_int(row.get("remaining"), 0))
    raw_rem = status.get("remaining_ships")
    if isinstance(raw_rem, Mapping):
        for raw_k, raw_v in raw_rem.items():
            k_s = str(raw_k).strip().lstrip("sS")
            if k_s.isascii() and k_s.isdigit() and int(k_s) > 0:
                out[int(k_s)] = max(0, _safe_strategy_int(raw_v, 0))
    return out


def _hole_required_ship_ids(hole: Mapping[str, object]) -> dict[int, int]:
    _ensure_ship_maps()
    out: dict[int, int] = {}
    raw_ids = hole.get("required_ship_ids")
    if isinstance(raw_ids, Mapping):
        for raw_k, raw_v in raw_ids.items():
            k_s = str(raw_k).strip().lstrip("sS")
            cnt = max(0, _safe_strategy_int(raw_v, 0))
            if k_s.isascii() and k_s.isdigit() and int(k_s) > 0 and cnt > 0:
                out[int(k_s)] = cnt
    raw_names = hole.get("required_ships")
    if isinstance(raw_names, Mapping):
        for raw_name, raw_v in raw_names.items():
            cnt = max(0, _safe_strategy_int(raw_v, 0))
            if cnt <= 0:
                continue
            skey = _KEY_BY_LOWER_NAME.get(str(raw_name or "").strip().lower(), "")
            if skey.startswith("s") and skey[1:].isdigit():
                out.setdefault(int(skey[1:]), cnt)
    return out


def _pick_attack_origin(state: GameState, *, target_galaxy: int, target_system: int) -> PlanetState | None:
    normal: list[PlanetState] = [p for p in state.planets if _norm_planet_type(p) not in _NON_COLONIES]
    if not normal:
        return None
    active = state.active_planet()
    active_pid = active.planet_id if active is not None else None

    def _sort_key(planet: PlanetState) -> tuple[float, int, int, int]:
        parsed = parse_coords(planet.coords)
        dist = (
            float(galaxy_sector_distance(target_galaxy, target_system, [(parsed.galaxy, parsed.system)]))
            if parsed is not None
            else float("inf")
        )
        max_sl = 1 + max(0, planet.building_level(10))
        used_sl = count_in_flight_fleets_for_planet(state, planet)
        free_tie = 0 if (max_sl - used_sl) > 0 else 1
        active_tie = 0 if (active_pid is not None and planet.planet_id == active_pid) else 1
        return (dist, free_tie, active_tie, int(planet.planet_id))

    normal.sort(key=_sort_key)
    return normal[0]


def _select_best_attack_hole(
    holes_raw: list[object],
    *,
    rem_ships: Mapping[int, int],
    strength_current: int | None,
    blocks: Mapping[str, object],
    blocked_classes: Mapping[str, object],
    class_verdicts: Mapping[str, object] | None = None,
    ref_now: float,
) -> tuple[Mapping[str, object], dict[int, int]] | None:
    best_score: tuple[int, int, int, int, int, int] | None = None
    best_pick: tuple[Mapping[str, object], dict[int, int]] | None = None

    for hole in holes_raw:
        if not isinstance(hole, Mapping) or bool(hole.get("attacked", False)):
            continue
        g = _safe_strategy_int(hole.get("galaxy"), 0)
        s = _safe_strategy_int(hole.get("system"), 0)
        if g <= 0 or s <= 0 or _safe_strategy_float(blocks.get(normalize_hole_block_key(g, s)), 0.0) > ref_now:
            continue
        lvl = hole.get("level_class")
        lvl_i = _safe_strategy_int(lvl, -1) if isinstance(lvl, int) else None
        if not class_has_ok_verdict(class_verdicts, lvl_i):
            continue
        if blocked_class_is_active(blocked_classes, lvl_i, now_ts=ref_now):
            continue
        req_power = max(0, _safe_strategy_int(hole.get("required_power"), 0))
        if strength_current is not None and req_power > strength_current:
            continue
        req_ids = _hole_required_ship_ids(hole)
        if any(rem_ships.get(sid, 0) < req_cnt for sid, req_cnt in req_ids.items()):
            continue
        emb = max(0, _safe_strategy_int(hole.get("reward_emblems"), 0))
        spice = max(0, _safe_strategy_int(hole.get("reward_spice"), 0))
        ship_plan = choose_alien_attack_ships(
            remaining_ships=rem_ships,
            shipdata={},
            required_power=float(req_power),
            required_ships=req_ids,
            reward_spice=spice,
        )
        if ship_plan.error is not None or not ship_plan.ships:
            continue
        hole_id = max(0, _safe_strategy_int(hole.get("hole_id"), 0))
        score = (emb, -req_power, spice, -g, -s, -hole_id)
        if best_score is None or score > best_score:
            best_score = score
            best_pick = (hole, dict(ship_plan.ships))

    return best_pick


def plan_alien_attack_action(
    state: GameState,
    config: StrategyConfig | None = None,
    *,
    alien_status: Mapping[str, object] | None = None,
    now_ts: float | None = None,
) -> PlannedAction | None:
    """Return a single P1 `ALIEN_ATTACK` action for the highest-emblem eligible Black Hole."""
    if resolve_universe_profile(state=state).alien_mode == "boss_off":
        return None
    cfg = config or StrategyConfig()
    if not bool(getattr(cfg, "allow_alien_attacks", False)):
        return None
    ref_now = _resolve_now_ts(state, now_ts)
    status = normalize_alien_status(alien_status, now_ts=ref_now)
    if not is_wave_window_active(status, now_ts=ref_now) or not bool(status.get("fleet_assembled")):
        return None
    att_max = status.get("attacks_max")
    att_used = status.get("attacks_used")
    if isinstance(att_max, int) and (att_max <= 0 or (isinstance(att_used, int) and att_used >= att_max)):
        return None
    rem_ships = _extract_remaining_wave_ships(status)
    if not any(cnt > 0 for cnt in rem_ships.values()):
        return None
    holes_raw = status.get("holes")
    if not isinstance(holes_raw, list) or not holes_raw:
        return None

    str_cur_raw = status.get("strength_current")
    strength_current = _safe_strategy_int(str_cur_raw, 0) if isinstance(str_cur_raw, int) else None
    blocks_raw = status.get("hole_blocks")
    blocked_cls_raw = status.get("blocked_classes")
    verdicts_raw = status.get("class_verdicts")
    best_pick = _select_best_attack_hole(
        holes_raw,
        rem_ships=rem_ships,
        strength_current=strength_current,
        blocks=blocks_raw if isinstance(blocks_raw, Mapping) else {},
        blocked_classes=blocked_cls_raw if isinstance(blocked_cls_raw, Mapping) else {},
        class_verdicts=verdicts_raw if isinstance(verdicts_raw, Mapping) else {},
        ref_now=ref_now,
    )
    if best_pick is None:
        return None

    hole, planned_ships = best_pick
    best_g = _safe_strategy_int(hole.get("galaxy"), 0)
    best_s = _safe_strategy_int(hole.get("system"), 0)
    origin = _pick_attack_origin(state, target_galaxy=best_g, target_system=best_s)
    if origin is None:
        return None

    emb = max(0, _safe_strategy_int(hole.get("reward_emblems"), 0))
    spice = max(0, _safe_strategy_int(hole.get("reward_spice"), 0))
    req_power = max(0, _safe_strategy_int(hole.get("required_power"), 0))
    hole_id = max(0, _safe_strategy_int(hole.get("hole_id"), 0))
    ship_summary = ", ".join(f"{cnt:,} {_ship_name(sid)}" for sid, cnt in sorted(planned_ships.items()))
    return PlannedAction(
        priority="P1",
        kind="ALIEN_ATTACK",
        planet_id=origin.planet_id,
        planet_coords=_safe_strategy_str(origin.coords),
        target_id=hole_id if hole_id > 0 else None,
        target_name=f"g={best_g},s={best_s}",
        reason=(
            f"Alien attack [{best_g:02d}:{best_s:03d}]: {emb:,} emblems + {spice:,} Spice "
            f"for power {req_power:,}; sending {ship_summary}"
        ),
        executable_now=True,
    )


def plan_alien_probe_action(
    state: GameState,
    config: StrategyConfig | None = None,
    *,
    alien_status: Mapping[str, object] | None = None,
    now_ts: float | None = None,
) -> PlannedAction | None:
    """Return a P2 `ALIEN_PROBE` action for the nearest un-verdicted Black Hole class."""
    _ = config
    if resolve_universe_profile(state=state).alien_mode == "boss_off":
        return None
    ref_now = _resolve_now_ts(state, now_ts)
    status = normalize_alien_status(alien_status, now_ts=ref_now)
    if not is_wave_window_active(status, now_ts=ref_now):
        return None
    if probes_used_last_24h(status, now_ts=ref_now) >= ALIEN_PROBE_MAX_PER_DAY:
        return None
    holes_raw = status.get("holes")
    if not isinstance(holes_raw, list) or not holes_raw:
        return None

    verdicts_raw = status.get("class_verdicts")
    verdicts = verdicts_raw if isinstance(verdicts_raw, Mapping) else {}
    blocked_cls_raw = status.get("blocked_classes")
    blocked_cls = blocked_cls_raw if isinstance(blocked_cls_raw, Mapping) else {}

    best_key: tuple[float, int, int, int, int] | None = None
    best_pick: tuple[Mapping[str, object], PlanetState, int, int, int] | None = None
    for hole in holes_raw:
        if not isinstance(hole, Mapping) or bool(hole.get("attacked", False)):
            continue
        lvl_raw = hole.get("level_class")
        lvl_i = _safe_strategy_int(lvl_raw, -1) if isinstance(lvl_raw, int) else -1
        if lvl_i < 0:
            continue
        if isinstance(verdicts.get(str(lvl_i)), Mapping) or blocked_class_is_active(blocked_cls, lvl_i, now_ts=ref_now):
            continue
        g = _safe_strategy_int(hole.get("galaxy"), 0)
        s = _safe_strategy_int(hole.get("system"), 0)
        if g <= 0 or s <= 0:
            continue
        origin = _pick_attack_origin(state, target_galaxy=g, target_system=s)
        if origin is None:
            continue
        parsed = parse_coords(origin.coords)
        dist = (
            float(galaxy_sector_distance(g, s, [(parsed.galaxy, parsed.system)]))
            if parsed is not None
            else float("inf")
        )
        hole_id = max(0, _safe_strategy_int(hole.get("hole_id"), 0))
        cand_key = (dist, lvl_i, g, s, hole_id)
        if best_key is None or cand_key < best_key:
            best_key = cand_key
            best_pick = (hole, origin, lvl_i, g, s)

    if best_pick is None:
        return None
    hole, origin, best_lvl, best_g, best_s = best_pick
    hole_id = max(0, _safe_strategy_int(hole.get("hole_id"), 0))
    return PlannedAction(
        priority="P2",
        kind="ALIEN_PROBE",
        planet_id=origin.planet_id,
        planet_coords=_safe_strategy_str(origin.coords),
        target_id=hole_id if hole_id > 0 else None,
        target_name=f"g={best_g},s={best_s}",
        reason=(
            f"Probe Alien Black Hole class l{best_lvl} eligibility at [{best_g:02d}:{best_s:03d}] via galaxy inspection"
        ),
        executable_now=True,
    )


def _pick_warship_planet(state: GameState, cfg: StrategyConfig) -> PlanetState | None:
    active = state.active_planet()
    pool = list(state.planets) if cfg.allow_multi_planet else ([active] if active else [])
    eligible: list[tuple[int, int, int, PlanetState]] = []
    for planet in pool:
        if planet is None or _norm_planet_type(planet) in _NON_COLONIES:
            continue
        if catalog.missing_prerequisites(
            "ships", _WARSHIP_SLUG, buildings=planet.buildings, researches=state.researches
        ):
            continue
        b9 = max(0, planet.building_level(WEAPONS_FACTORY))
        is_act = 0 if (active is not None and planet.planet_id == active.planet_id) else 1
        eligible.append((-b9, is_act, int(planet.planet_id), planet))
    if not eligible:
        return None
    eligible.sort(key=lambda item: item[:3])
    return eligible[0][3]


def _hole_required_warships(hole: Mapping[str, object]) -> int:
    req_ids = _hole_required_ship_ids(hole)
    if _WARSHIP_ID in req_ids:
        return req_ids[_WARSHIP_ID]
    req_named = hole.get("required_ships")
    if isinstance(req_named, Mapping):
        for name, cnt in req_named.items():
            if "warship" in str(name).lower():
                return max(0, _safe_strategy_int(cnt, 0))
    return 0


def _build_warship_order(
    state: GameState,
    origin: PlanetState,
    *,
    missing: int,
    target: int,
    matching_holes: int,
    max_emblems: int,
    existing_plan: Sequence[PlannedAction],
    priority_resource_need: Mapping[int, object] | None,
    rem_end_h: float | None = None,
) -> tuple[int, PlannedAction | None]:
    if rem_end_h is not None and rem_end_h <= 0.0:
        return 0, None
    offer = _ship_offer_map(origin).get(_WARSHIP_ID)
    info = catalog.resolve_unit("ships", _WARSHIP_SLUG) or {}
    unit_cost = (
        offer.cost
        if (offer is not None and not offer.cost.is_zero())
        else _resources_from_dict(info.get("base_cost", {}))
    )
    reserve = _planet_next_build_reserve(origin, existing_plan, priority_resource_need)
    surplus = Resources(
        pig_iron=max(0, origin.resources.pig_iron - reserve.pig_iron),
        metal=max(0, origin.resources.metal - reserve.metal),
        kryptonite=max(0, origin.resources.kryptonite - reserve.kryptonite),
        spice=max(0, origin.resources.spice - reserve.spice),
    )
    order_qty = min(
        missing,
        _max_affordable(surplus, unit_cost),
        _max_units_in_48h(state, origin, _WARSHIP_SLUG),
    )
    if rem_end_h is not None:
        sp_raw = _safe_strategy_float(getattr(state, "speedup_factor", 1.0), 1.0)
        fit_end = max_ship_order_quantity_before_end(
            _WARSHIP_ID,
            wf_level=max(1, origin.building_level(WEAPONS_FACTORY)),
            micro_level=max(0, origin.building_level(17)),
            speedup=sp_raw if sp_raw > 0.0 else 1.0,
            queued_hours=0.0,
            rem_end_hours=rem_end_h,
        )
        if fit_end is not None:
            order_qty = min(order_qty, fit_end)
    if order_qty < _MIN_WARSHIP_ORDER_QTY:
        return 0, None
    noun = "hole asks" if matching_holes == 1 else "holes ask"
    reason = (
        f"{AI_ALIEN_FLEET_TAG} {order_qty} Warships: "
        f"{matching_holes} {noun} for up to {target}, {max_emblems:,} emblems each"
    )
    action = PlannedAction(
        priority="P2",
        kind="BUILD_SHIP",
        planet_id=origin.planet_id,
        planet_coords=_safe_strategy_str(origin.coords),
        target_id=_WARSHIP_ID,
        target_name=(_safe_strategy_str(offer.name) if offer is not None else "") or "Warship",
        target_level=order_qty,
        cost=unit_cost,
        missing=Resources(),
        reason=reason,
        executable_now=True,
    )
    return order_qty, action


@dataclass(frozen=True)
class AlienWarshipPlan:
    """Computed Alien Wave Warship buildup summary and optional P2 `BUILD_SHIP` order."""

    target: int
    owned_s5: int
    tactical_strength: int
    matching_holes: int
    max_emblems: int
    missing: int
    factory_busy: bool
    planet_id: int | None
    order_qty: int
    action: PlannedAction | None


def compute_alien_warship_target(
    state: GameState,
    config: StrategyConfig | None = None,
    *,
    alien_status: Mapping[str, object] | None = None,
    existing_plan: Sequence[PlannedAction] = (),
    priority_resource_need: Mapping[int, object] | None = None,
    now_ts: float | None = None,
) -> AlienWarshipPlan:
    """Compute target Warships (`s5`) from scanned holes whose class verdict is `ok`."""
    if resolve_universe_profile(state=state).alien_mode == "boss_off":
        return AlienWarshipPlan(
            target=0,
            owned_s5=0,
            tactical_strength=0,
            matching_holes=0,
            max_emblems=0,
            missing=0,
            factory_busy=False,
            planet_id=None,
            order_qty=0,
            action=None,
        )
    cfg = config or StrategyConfig()
    warship_max = max(0, _safe_strategy_int(getattr(cfg, "alien_warship_max", 150), 150))
    origin = _pick_warship_planet(state, cfg)
    ref_now = _resolve_now_ts(state, now_ts)
    counts, factory_busy = _collect_owned_fleet_and_factory_busy(state, origin, now_ts=ref_now)
    owned_s5 = counts.get(_WARSHIP_KEY, 0)
    tactical_strength = sum(cnt * _ship_attack_power(skey) for skey, cnt in counts.items())

    norm_status = normalize_alien_status(alien_status, now_ts=ref_now)
    holes_raw = norm_status.get("holes")
    holes = holes_raw if isinstance(holes_raw, list) else []
    blocked_cls_raw = norm_status.get("blocked_classes")
    blocked_cls = blocked_cls_raw if isinstance(blocked_cls_raw, Mapping) else {}
    verdicts_raw = norm_status.get("class_verdicts")
    verdicts = verdicts_raw if isinstance(verdicts_raw, Mapping) else {}
    fitting: list[tuple[int, int]] = []
    if bool(getattr(cfg, "alien_warship_auto", True)) and warship_max > 0:
        for hole in holes:
            if not isinstance(hole, Mapping):
                continue
            lvl_raw = hole.get("level_class")
            lvl_i = _safe_strategy_int(lvl_raw, -1) if isinstance(lvl_raw, int) else -1
            if lvl_i < 0 or not class_has_ok_verdict(verdicts, lvl_i):
                continue
            if blocked_class_is_active(blocked_cls, lvl_i, now_ts=ref_now):
                continue
            req_s5 = _hole_required_warships(hole)
            if req_s5 <= 0:
                continue
            cand_target = min(req_s5, warship_max)
            hole_power = max(0, _safe_strategy_int(hole.get("required_power"), 0))
            added_s5 = max(0, cand_target - owned_s5)
            if 4 * hole_power <= tactical_strength + added_s5 * _WARSHIP_ATTACK:
                fitting.append((cand_target, max(0, _safe_strategy_int(hole.get("reward_emblems"), 0))))

    target = max((t for t, _ in fitting), default=0)
    matching_holes = len(fitting)
    max_emblems = max((e for _, e in fitting), default=0)
    missing = max(0, target - owned_s5)
    rem_end_h = resolve_remaining_end_hours(state, cfg, now_ts=ref_now)
    order_qty, action = (
        _build_warship_order(
            state,
            origin,
            missing=missing,
            target=target,
            matching_holes=matching_holes,
            max_emblems=max_emblems,
            existing_plan=existing_plan,
            priority_resource_need=priority_resource_need,
            rem_end_h=rem_end_h,
        )
        if (
            bool(getattr(cfg, "alien_warship_auto", True))
            and bool(cfg.allow_shipyard)
            and missing >= _MIN_WARSHIP_ORDER_QTY
            and origin is not None
            and not factory_busy
        )
        else (0, None)
    )
    return AlienWarshipPlan(
        target=target,
        owned_s5=owned_s5,
        tactical_strength=tactical_strength,
        matching_holes=matching_holes,
        max_emblems=max_emblems,
        missing=missing,
        factory_busy=factory_busy,
        planet_id=origin.planet_id if origin is not None else None,
        order_qty=order_qty,
        action=action,
    )


def plan_alien_warship_action(
    state: GameState,
    config: StrategyConfig | None = None,
    *,
    alien_status: Mapping[str, object] | None = None,
    existing_plan: Sequence[PlannedAction] = (),
    priority_resource_need: Mapping[int, object] | None = None,
    now_ts: float | None = None,
) -> PlannedAction | None:
    """Return a P2 `BUILD_SHIP` action for `s5` Warships when Alien Wave targets apply."""
    return compute_alien_warship_target(
        state,
        config,
        alien_status=alien_status,
        existing_plan=existing_plan,
        priority_resource_need=priority_resource_need,
        now_ts=now_ts,
    ).action


__all__ = [
    "AlienWarshipPlan",
    "compute_alien_warship_target",
    "plan_alien_attack_action",
    "plan_alien_probe_action",
    "plan_alien_warship_action",
]
