"""Pure raid cargo sizing and Transmitter (`s3`) auto-growth target planner."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
import re
import time

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import normalize_coords
from backend.combat.points import estimate_planet_hourly_economy
from backend.combat.raid_fleet import lootable_resources
from backend.combat.simulator import CombatReport
from backend.combat.specs import plunder_percent_for_specs
from backend.core import catalog
from backend.core.config import StrategyConfig
from backend.core.model import (
    GameState,
    PlanetState,
    PlannedAction,
    Resources,
    count_in_flight_ships_by_planet,
    is_in_flight_fleet_job,
)
from backend.core.raid_ships import raid_hulls_docked
from backend.planner.heuristics._common import (
    _norm_planet_type,
    _resources_from_dict,
    _safe_strategy_float,
    _safe_strategy_int,
    _safe_strategy_str,
)
from backend.planner.heuristics._fleet_bash import _hydrate_bash_tracker
from backend.planner.heuristics._fleet_target_stock import own_raids_by_target, stock_after_own_raids
from backend.planner.heuristics._types import (
    _TRANSPORT_HULL_KEYS,
    AI_RAID_CARGO_TAG,
    WEAPONS_FACTORY,
)

_S3_ID: int = 3
_S3_KEY: str = "s3"
_S3_SLUG: str = "transmitter"
_S3_NAME: str = "Transmitter"
_MICRO_SYSTEM_ID: int = 17
_BLOCK_SMALL: int = 40
_BLOCK_SMALL_THRESHOLD: int = 40
_BLOCK_LARGE: int = 20
_MIN_ORDER_QTY: int = 5
_PACKAGE_LIMIT_SECONDS: float = 48.0 * 3600.0
_PRIO_ORDER: dict[str, int] = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
_QUEUED_DETAIL_RE: re.Pattern[str] = re.compile(r"(\d[\d.,']*)\s*queued\b", re.IGNORECASE | re.ASCII)
_LEAD_COUNT_RE: re.Pattern[str] = re.compile(r"^\s*(\d[\d.,']*)\s*[x×]?\s+(.+)$", re.ASCII)
_TRAIL_COUNT_RE: re.Pattern[str] = re.compile(r"\bx\s*(\d[\d.,']*)\b", re.IGNORECASE | re.ASCII)


@dataclass(frozen=True)
class RaidCargoPlan:
    """Computed raid cargo snapshot and optional Transmitter (`s3`) build order."""

    lootable_now: int
    cargo_have: int
    want: int
    s3_owned: int
    s3_queued: int | None
    block: int
    factory_busy: bool = False
    planet_id: int | None = None
    order_qty: int = 0
    action: PlannedAction | None = None

    def to_summary(self) -> dict[str, object]:
        """Serialize measurement fields for `plan_eval_samples` and dashboard combat overview."""
        return {
            "lootable_now": int(self.lootable_now),
            "cargo_have": int(self.cargo_have),
            "want": int(self.want),
            "s3_owned": int(self.s3_owned),
            "s3_queued": int(self.s3_queued) if self.s3_queued is not None else None,
            "block": int(self.block),
            "factory_busy": bool(self.factory_busy),
        }


def _fmt_compact_amount(value: int | float) -> str:
    val = max(0.0, float(value))
    if val >= 1_000_000_000.0:
        return f"{val / 1_000_000_000.0:.1f}B"
    if val >= 1_000_000.0:
        return f"{val / 1_000_000.0:.1f}M"
    if val >= 1_000.0:
        return f"{val / 1_000.0:.1f}k"
    return str(int(round(val)))


def _max_affordable(resources: Resources, unit_cost: Resources) -> int:
    limit: int | None = None
    for rk in ("pig_iron", "metal", "kryptonite", "spice"):
        need = max(0, _safe_strategy_int(getattr(unit_cost, rk, 0), 0))
        if need <= 0:
            continue
        have = max(0, _safe_strategy_int(getattr(resources, rk, 0), 0))
        fit = have // need
        limit = fit if limit is None else min(limit, fit)
    return max(0, limit or 0)


def _max_units_in_48h(state: GameState, planet: PlanetState, slug: str) -> int:
    info = catalog.resolve_unit("ships", slug) or {}
    base_s = _safe_strategy_float(info.get("base_build_time_s", 0.0), 0.0)
    if base_s <= 0.0:
        return 1_000_000_000
    wf_lvl = min(max(1, planet.building_level(WEAPONS_FACTORY)), 1_000_000)
    micro_lvl = max(0, min(60, planet.building_level(_MICRO_SYSTEM_ID)))
    econ = estimate_planet_hourly_economy(state, planet)
    speedup = max(1.0, _safe_strategy_float(econ.get("speedup_factor"), 1.0))
    divisor = max(1.0, float(wf_lvl) * float(2**micro_lvl) * speedup)
    per_ship_s = base_s / divisor
    if per_ship_s <= 0.0:
        return 1_000_000_000
    return max(0, int((_PACKAGE_LIMIT_SECONDS + 1e-9) // per_ship_s))


def _resolve_now_ts(state: GameState, now_ts: float | None) -> float:
    if now_ts is not None:
        return _safe_strategy_float(now_ts, time.time())
    st_ts = _safe_strategy_float(getattr(state, "timestamp", 0.0), 0.0)
    return st_ts if st_ts > 0.0 else time.time()


def _lootable_now_for_state(state: GameState, cfg: StrategyConfig, *, now_ts: float | None = None) -> int:
    ref_now = _resolve_now_ts(state, now_ts)
    bash_tracker, _latest_sys, stats_sources = _hydrate_bash_tracker(state, getattr(state, "raid_stats", None), ref_now)
    own_raids = own_raids_by_target(stats_sources)
    own_coords = {normalize_coords(p.coords) for p in (getattr(state, "planets", ()) or ()) if p.coords}
    plunder_pct = plunder_percent_for_specs(getattr(state, "specs", None))
    min_loot = max(0.0, _safe_strategy_float(getattr(cfg, "raid_min_loot_spice_eq", 1500.0), 1500.0))

    seen: set[str] = set()
    lootable_total = 0
    for raw in getattr(state, "raid_targets", ()) or ():
        if not isinstance(raw, Mapping):
            continue
        raw_c = catalog.safe_key(raw.get("coords") or raw.get("target_coords") or "").strip()
        if not raw_c:
            continue
        norm_c = normalize_coords(raw_c)
        if not norm_c or norm_c in own_coords or norm_c in seen:
            continue
        blocked_until = _safe_strategy_float(raw.get("blocked_until_ts"), 0.0)
        if blocked_until > ref_now:
            bash_tracker.record_block(norm_c, blocked_until, reason=_safe_strategy_str(raw.get("block_reason")))
            continue

        is_spacia = bool(raw.get("is_spacia", False))
        owner = catalog.safe_key(raw.get("owner") or "")
        pname = catalog.safe_key(raw.get("planet_name") or "")
        alt_name = catalog.safe_key(raw.get("name") or "")
        explicit_color = catalog.safe_key(raw.get("status_color") or "").strip().lower()
        status_color = (
            explicit_color
            if explicit_color
            else ("purple" if is_spacia else ("light_red" if raw.get("is_inactive") is False else "yellow"))
        )
        is_free = status_color == "free" or (
            not owner and (raw.get("uninhabited_fields") is not None or raw.get("colonize_max_fields") is not None)
        )
        if is_free:
            continue
        if not is_spacia and status_color in ("free", "blue", "green", "white", "purple", "dark_red"):
            continue
        is_inactive = status_color == "yellow"
        if not (is_spacia or is_inactive or (cfg.allow_pvp_in_az and status_color == "light_red")):
            continue
        if not is_spacia and not owner and not pname and not alt_name:
            continue
        if not bash_tracker.can_attack(norm_c, is_inactive=is_inactive, is_spacia=is_spacia, timestamp=ref_now):
            continue

        raw_fleet = raw.get("fleet")
        raw_defense = raw.get("defense")
        if isinstance(raw_fleet, Mapping) and any(_safe_strategy_int(v, 0) > 0 for v in raw_fleet.values()):
            continue
        if isinstance(raw_defense, Mapping) and any(_safe_strategy_int(v, 0) > 0 for v in raw_defense.values()):
            continue

        res_map = raw.get("resources") if isinstance(raw.get("resources"), Mapping) else raw
        spied_res = _resources_from_dict(res_map)
        if spied_res.is_zero():
            continue
        spied_ts = _safe_strategy_float(raw.get("last_spied_ts"), 0.0)
        left = stock_after_own_raids(
            spied_res, norm_c, spied_ts, own_raids.get(norm_c, ()), plunder_percent=plunder_pct
        )
        if left.is_zero():
            continue

        loot_res = Resources(
            pig_iron=(max(0, left.pig_iron) * plunder_pct) // 100,
            metal=(max(0, left.metal) * plunder_pct) // 100,
            kryptonite=(max(0, left.kryptonite) * plunder_pct) // 100,
            spice=(max(0, left.spice) * plunder_pct) // 100,
        )
        if catalog.spice_equivalent(loot_res) < min_loot:
            continue
        report = CombatReport(target_coords=norm_c, owner=owner, resources=left, is_spacia=is_spacia)
        seen.add(norm_c)
        lootable_total += lootable_resources(report, plunder_percent=plunder_pct)
    return lootable_total


def _empire_cargo_hull_counts(state: GameState) -> dict[str, int]:
    counts: dict[str, int] = dict.fromkeys(_TRANSPORT_HULL_KEYS, 0)
    for planet in getattr(state, "planets", ()) or ():
        ships_m = getattr(planet, "ships", None) or {}
        if isinstance(ships_m, Mapping):
            for key in _TRANSPORT_HULL_KEYS:
                counts[key] += max(0, _safe_strategy_int(ships_m.get(key, 0), 0))
    raw_flight = count_in_flight_ships_by_planet(state)
    emp_flight = raw_flight.get("empire_in_flight") if isinstance(raw_flight, Mapping) else None
    if isinstance(emp_flight, Mapping):
        for key in _TRANSPORT_HULL_KEYS:
            counts[key] += max(0, _safe_strategy_int(emp_flight.get(key, 0), 0))
    return counts


def _parse_queued_s3_count(job: object) -> int | None:
    detail = _safe_strategy_str(getattr(job, "detail", ""))
    name = _safe_strategy_str(getattr(job, "name", ""))
    if m_det := _QUEUED_DETAIL_RE.search(detail):
        cnt = _safe_strategy_int(re.sub(r"\D", "", m_det.group(1)), 0)
        return cnt if cnt > 0 else None
    if m_pre := _LEAD_COUNT_RE.match(name):
        cnt = _safe_strategy_int(re.sub(r"\D", "", m_pre.group(1)), 0)
        if cnt > 0:
            return cnt
    if m_post := _TRAIL_COUNT_RE.search(name):
        cnt = _safe_strategy_int(re.sub(r"\D", "", m_post.group(1)), 0)
        if cnt > 0:
            return cnt
    tlvl = getattr(job, "target_level", None)
    if tlvl is not None:
        cnt = _safe_strategy_int(tlvl, 0)
        if cnt > 0:
            return cnt
    return None


def _scan_shipyard_queues(state: GameState, target_planet: PlanetState | None) -> tuple[int | None, bool]:
    st_ts = _safe_strategy_float(getattr(state, "timestamp", 0.0), 0.0)
    active_p = state.active_planet()
    active_pid = active_p.planet_id if active_p is not None else None
    target_coords = normalize_coords(target_planet.coords) if target_planet is not None else ""

    s3_total = 0
    s3_unknown = False
    factory_busy = False
    for job in getattr(state, "active_queues", ()) or ():
        cat = _safe_strategy_str(getattr(job, "category", "")).strip().lower()
        if cat not in ("fleet", "ship", "shipyard"):
            continue
        if is_in_flight_fleet_job(job):
            continue
        detail_low = _safe_strategy_str(getattr(job, "detail", "")).strip().lower()
        if detail_low.startswith(("outbound", "returning", "in flight")):
            continue
        fin_ts = _safe_strategy_float(getattr(job, "finish_ts", None), 0.0)
        if fin_ts > 0.0 and st_ts > 0.0 and fin_ts <= st_ts:
            continue

        if target_planet is not None:
            orig_c = normalize_coords(_safe_strategy_str(getattr(job, "origin_coords", "")))
            if (orig_c and orig_c == target_coords) or (not orig_c and target_planet.planet_id == active_pid):
                factory_busy = True

        tid = catalog.safe_optional_int(getattr(job, "target_id", None), None)
        name_low = _safe_strategy_str(getattr(job, "name", "")).lower()
        if tid == _S3_ID or "transmitter" in name_low:
            cnt = _parse_queued_s3_count(job)
            if cnt is None:
                s3_unknown = True
            else:
                s3_total += cnt

    return (None if s3_unknown else s3_total), factory_busy


def _pick_raid_cargo_planet(state: GameState, cfg: StrategyConfig) -> PlanetState | None:
    active = state.active_planet()
    candidates: list[PlanetState] = [
        p
        for p in (getattr(state, "planets", ()) or ())
        if isinstance(p, PlanetState)
        and (cfg.allow_multi_planet or (active is not None and p.planet_id == active.planet_id))
        and _norm_planet_type(p) not in ("raid", "asteroid")
        and not catalog.missing_prerequisites("ships", _S3_SLUG, buildings=p.buildings, researches=state.researches)
    ]
    if not candidates:
        return None
    candidates.sort(
        key=lambda p: (
            -p.building_level(WEAPONS_FACTORY),
            -sum(raid_hulls_docked(p.ships).values()),
            0 if (active is not None and p.planet_id == active.planet_id) else 1,
            p.planet_id,
        )
    )
    return candidates[0]


def _planet_next_build_reserve(
    planet: PlanetState,
    existing_plan: Sequence[PlannedAction],
    priority_resource_need: Mapping[int, object] | None,
) -> Resources:
    best_key: tuple[int, int] | None = None
    best_cost: Resources | None = None
    for idx, act in enumerate(existing_plan):
        if act.planet_id != planet.planet_id or act.kind not in ("BUILD", "WAIT_RESOURCES") or act.cost.is_zero():
            continue
        rank_key = (_PRIO_ORDER.get(act.priority, 9), idx)
        if best_key is None or rank_key < best_key:
            best_key = rank_key
            best_cost = act.cost
    if best_cost is not None:
        return best_cost
    if isinstance(priority_resource_need, Mapping) and planet.planet_id in priority_resource_need:
        raw_need = priority_resource_need[planet.planet_id]
        need_res = (
            raw_need
            if isinstance(raw_need, Resources)
            else (_resources_from_dict(raw_need) if isinstance(raw_need, Mapping) else Resources())
        )
        if not need_res.is_zero():
            stock = planet.resources
            return Resources(
                pig_iron=(max(0, stock.pig_iron) + max(0, need_res.pig_iron)) if need_res.pig_iron > 0 else 0,
                metal=(max(0, stock.metal) + max(0, need_res.metal)) if need_res.metal > 0 else 0,
                kryptonite=(max(0, stock.kryptonite) + max(0, need_res.kryptonite)) if need_res.kryptonite > 0 else 0,
                spice=(max(0, stock.spice) + max(0, need_res.spice)) if need_res.spice > 0 else 0,
            )
    return Resources()


def _build_raid_cargo_order(
    state: GameState,
    chosen: PlanetState,
    *,
    block: int,
    lootable_now: int,
    cargo_have: int,
    want: int,
    existing_plan: Sequence[PlannedAction],
    priority_resource_need: Mapping[int, object] | None,
) -> tuple[int, PlannedAction | None]:
    offer = next((o for o in (chosen.ship_offers or ()) if o.unit_id == _S3_ID), None)
    info = catalog.resolve_unit("ships", _S3_SLUG) or {}
    unit_cost = (
        offer.cost
        if (offer is not None and not offer.cost.is_zero())
        else _resources_from_dict(info.get("base_cost", {}))
    )
    reserve = _planet_next_build_reserve(chosen, existing_plan, priority_resource_need)
    surplus = Resources(
        pig_iron=max(0, chosen.resources.pig_iron - reserve.pig_iron),
        metal=max(0, chosen.resources.metal - reserve.metal),
        kryptonite=max(0, chosen.resources.kryptonite - reserve.kryptonite),
        spice=max(0, chosen.resources.spice - reserve.spice),
    )
    order_qty = min(block, _max_affordable(surplus, unit_cost), _max_units_in_48h(state, chosen, _S3_SLUG))
    if order_qty < _MIN_ORDER_QTY:
        return 0, None

    reason = (
        f"{AI_RAID_CARGO_TAG} {order_qty} Transmitters: "
        f"lootable {_fmt_compact_amount(lootable_now)}, "
        f"cargo {_fmt_compact_amount(cargo_have)}, "
        f"want {_fmt_compact_amount(want)}"
    )
    action = PlannedAction(
        priority="P2",
        kind="BUILD_SHIP",
        planet_id=chosen.planet_id,
        planet_coords=_safe_strategy_str(chosen.coords),
        target_id=_S3_ID,
        target_name=(_safe_strategy_str(offer.name) if offer is not None else "") or _S3_NAME,
        target_level=order_qty,
        cost=unit_cost,
        missing=Resources(),
        reason=reason,
        executable_now=True,
    )
    return order_qty, action


def compute_raid_cargo_target(
    state: GameState,
    config: StrategyConfig | None = None,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    priority_resource_need: Mapping[int, object] | None = None,
    now_ts: float | None = None,
) -> RaidCargoPlan:
    """Compute empire Transmitter (`s3`) raid cargo deficit, block target, planet, and affordable order."""
    cfg = config or StrategyConfig()
    lootable_now = _lootable_now_for_state(state, cfg, now_ts=now_ts)
    hull_counts = _empire_cargo_hull_counts(state)
    s3_owned = hull_counts[_S3_KEY]
    miner_spec = max(0, _safe_strategy_int((getattr(state, "specs", None) or {}).get("miner", 0), 0))
    cargo_have = fleet_cargo_capacity(hull_counts, miner_spec_level=miner_spec)

    fill_share = max(0.05, min(1.0, _safe_strategy_float(getattr(cfg, "raid_cargo_fill_share", 0.5), 0.5)))
    max_tx = max(0, _safe_strategy_int(getattr(cfg, "raid_cargo_max_transmitters", 600), 600))
    cap_ceiling = fleet_cargo_capacity(
        {"s1": hull_counts["s1"], "s2": hull_counts["s2"], "s3": max_tx},
        miner_spec_level=miner_spec,
    )
    want = min(int(round(fill_share * lootable_now)), cap_ceiling)
    per_s3_cargo = max(1, fleet_cargo_capacity({_S3_KEY: 1}, miner_spec_level=miner_spec))

    chosen = _pick_raid_cargo_planet(state, cfg)
    s3_queued, factory_busy = _scan_shipyard_queues(state, chosen)

    auto_on = bool(getattr(cfg, "raid_cargo_auto", True))
    if not auto_on or lootable_now <= 0 or cargo_have >= want or s3_owned >= max_tx:
        block = 0
    else:
        raw_block = _BLOCK_SMALL if s3_owned < _BLOCK_SMALL_THRESHOLD else _BLOCK_LARGE
        needed = int(math.ceil((want - cargo_have) / float(per_s3_cargo)))
        headroom = max(0, max_tx - s3_owned)
        queued_cnt = s3_queued if isinstance(s3_queued, int) else 0
        block = max(0, min(raw_block, headroom, needed) - queued_cnt)

    order_qty = 0
    action: PlannedAction | None = None
    if block >= _MIN_ORDER_QTY and chosen is not None and not factory_busy and cfg.allow_shipyard:
        order_qty, action = _build_raid_cargo_order(
            state,
            chosen,
            block=block,
            lootable_now=lootable_now,
            cargo_have=cargo_have,
            want=want,
            existing_plan=existing_plan,
            priority_resource_need=priority_resource_need,
        )

    return RaidCargoPlan(
        lootable_now=lootable_now,
        cargo_have=cargo_have,
        want=want,
        s3_owned=s3_owned,
        s3_queued=s3_queued,
        block=block,
        factory_busy=factory_busy,
        planet_id=chosen.planet_id if chosen is not None else None,
        order_qty=order_qty,
        action=action,
    )


def summarize_raid_cargo(
    state: GameState,
    config: StrategyConfig | None = None,
    *,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Return telemetry summary dict `{lootable_now, cargo_have, want, s3_owned, s3_queued, block, factory_busy}`."""
    return compute_raid_cargo_target(state, config, now_ts=now_ts).to_summary()


def plan_raid_cargo_action(
    state: GameState,
    config: StrategyConfig | None = None,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    priority_resource_need: Mapping[int, object] | None = None,
    now_ts: float | None = None,
) -> PlannedAction | None:
    """Return a single executable `BUILD_SHIP` action for `s3` when raid cargo expansion applies."""
    return compute_raid_cargo_target(
        state,
        config,
        existing_plan=existing_plan,
        priority_resource_need=priority_resource_need,
        now_ts=now_ts,
    ).action


__all__ = [
    "RaidCargoPlan",
    "compute_raid_cargo_target",
    "plan_raid_cargo_action",
    "summarize_raid_cargo",
]
