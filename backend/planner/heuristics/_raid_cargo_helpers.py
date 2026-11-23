"""Internal loot, cargo-capacity, and shipyard-queue helpers for raid cargo targeting."""

from __future__ import annotations

from collections.abc import Mapping
import re
import time

from backend.combat.flight import normalize_coords
from backend.combat.raid_fleet import lootable_resources
from backend.combat.simulator import CombatReport
from backend.combat.specs import plunder_percent_for_specs
from backend.core import catalog
from backend.core.config import StrategyConfig
from backend.core.model import (
    GameState,
    PlanetState,
    Resources,
    count_in_flight_ships_by_planet,
    is_in_flight_fleet_job,
)
from backend.planner.heuristics._common import (
    _resources_from_dict,
    _safe_strategy_float,
    _safe_strategy_int,
    _safe_strategy_str,
)
from backend.planner.heuristics._fleet_bash import _hydrate_bash_tracker
from backend.planner.heuristics._fleet_target_stock import own_raids_by_target, stock_after_own_raids
from backend.planner.heuristics._types import _TRANSPORT_HULL_KEYS

_S3_ID: int = 3
_QUEUED_DETAIL_RE: re.Pattern[str] = re.compile(r"(\d[\d.,']*)\s*queued\b", re.IGNORECASE | re.ASCII)
_LEAD_COUNT_RE: re.Pattern[str] = re.compile(r"^\s*(\d[\d.,']*)\s*[x×]?\s+(.+)$", re.ASCII)
_TRAIL_COUNT_RE: re.Pattern[str] = re.compile(r"\bx\s*(\d[\d.,']*)\b", re.IGNORECASE | re.ASCII)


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
