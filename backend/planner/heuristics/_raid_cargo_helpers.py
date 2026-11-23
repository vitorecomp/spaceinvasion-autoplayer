"""Internal loot, cargo-capacity, and shipyard-queue helpers for raid cargo targeting."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from fractions import Fraction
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
    PlannedAction,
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
from backend.planner.heuristics._types import _TRANSPORT_HULL_KEYS, AI_RAID_CARGO_TAG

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


def _report_field(row: object, key: str, default: object = None) -> object:
    if isinstance(row, Mapping):
        return row.get(key, default)
    return getattr(row, key, default)


def _safe_fraction_float(num: int, den: int) -> float:
    if num <= 0 or den <= 0:
        return 0.0
    try:
        val = float(Fraction(num, den))
    except OverflowError:
        return 1e300
    return val if val >= 0.0 else 0.0


def _won_raid_loot_24h(state: GameState, ref_now: float) -> tuple[bool, int]:
    """Return `(has_24h_battle_history, total_won_loot_all_4_resources)` from `state.raid_stats['battle_reports']`."""
    rs = getattr(state, "raid_stats", None)
    if not isinstance(rs, Mapping):
        return False, 0
    raw_reports = rs.get("battle_reports")
    if not isinstance(raw_reports, Sequence) or isinstance(raw_reports, (str, bytes)):
        return False, 0

    cutoff = ref_now - 86_400.0
    skew_max = ref_now + 60.0
    has_history = False
    won_loot = 0
    for row in raw_reports:
        if not isinstance(row, Mapping) and not hasattr(row, "ts"):
            continue
        ts = _safe_strategy_float(_report_field(row, "ts", 0.0), 0.0)
        if ts <= 0.0 or ts < cutoff or ts > skew_max:
            continue
        has_history = True
        won_val = _report_field(row, "won", None)
        if won_val is not None:
            is_win = bool(won_val)
        else:
            is_win = _safe_strategy_str(_report_field(row, "outcome", "")).strip().lower() == "win"
        if not is_win:
            continue
        loot_obj = _report_field(row, "loot", None)
        if isinstance(loot_obj, Mapping):
            won_loot += (
                max(0, _safe_strategy_int(loot_obj.get("pig_iron"), 0))
                + max(0, _safe_strategy_int(loot_obj.get("metal"), 0))
                + max(0, _safe_strategy_int(loot_obj.get("kryptonite"), 0))
                + max(0, _safe_strategy_int(loot_obj.get("spice"), 0))
            )
        else:
            won_loot += (
                max(0, _safe_strategy_int(_report_field(row, "pig_iron", 0), 0))
                + max(0, _safe_strategy_int(_report_field(row, "metal", 0), 0))
                + max(0, _safe_strategy_int(_report_field(row, "kryptonite", 0), 0))
                + max(0, _safe_strategy_int(_report_field(row, "spice", 0), 0))
            )
    return has_history, won_loot


def _compute_raid_cargo_payback(
    state: GameState,
    *,
    ref_now: float,
    lootable_now: int,
    cargo_have: int,
    block: int,
    per_s3_cargo: int,
    unit_cost_mk: int,
) -> tuple[float, float | None]:
    """Return `(loot_per_cargo_per_hour, payback_hours)` using 24h won battle reports or excess-loot fallback."""
    has_history, won_loot_24h = _won_raid_loot_24h(state, ref_now)
    block_cnt = max(0, block)
    block_cargo = block_cnt * max(1, per_s3_cargo)
    block_cost_mk = block_cnt * max(0, unit_cost_mk)

    if has_history and cargo_have > 0:
        rate_num = max(0, won_loot_24h)
        rate_den = 24 * cargo_have
    elif block_cnt > 0 and block_cargo > 0:
        excess = max(0, lootable_now - max(0, cargo_have))
        rate_num = min(excess, block_cargo)
        rate_den = 4 * block_cargo
    else:
        rate_num = 0
        rate_den = 1

    rate = _safe_fraction_float(rate_num, rate_den)
    if block_cnt <= 0 or block_cargo <= 0:
        return rate, None
    if rate_num <= 0:
        return 0.0, None
    if block_cost_mk == 0:
        return rate, 0.0
    payback = _safe_fraction_float(block_cost_mk * rate_den, rate_num * block_cargo)
    return rate, payback


def hold_program_steps_for_p1_raid_cargo(
    state: GameState,
    actions: list[PlannedAction],
    raid_cargo_acts: Sequence[PlannedAction],
) -> None:
    """Hold lower-ranked P1 Research/Starbase steps on the same planet while P1 raid cargo awaits resources."""
    planets_by_id = {p.planet_id: p for p in (getattr(state, "planets", ()) or ())}
    for rc_act in raid_cargo_acts:
        if rc_act.priority != "P1" or rc_act.kind != "BUILD_SHIP" or rc_act.executable_now:
            continue
        if AI_RAID_CARGO_TAG not in _safe_strategy_str(rc_act.reason):
            continue
        planet = planets_by_id.get(rc_act.planet_id)
        qty = max(1, _safe_strategy_int(rc_act.target_level, 1))
        rc_total = Resources(
            pig_iron=max(0, rc_act.cost.pig_iron) * qty,
            metal=max(0, rc_act.cost.metal) * qty,
            kryptonite=max(0, rc_act.cost.kryptonite) * qty,
            spice=max(0, rc_act.cost.spice) * qty,
        )
        for idx, act in enumerate(actions):
            if act.priority != "P1" or act.manual_queue_id is not None or not act.executable_now:
                continue
            if act.planet_id != rc_act.planet_id:
                continue
            rsn_s = _safe_strategy_str(act.reason)
            rsn_low = rsn_s.lower()
            is_prog_step = (
                act.kind == "RESEARCH"
                or rsn_s.startswith("Starbase program:")
                or (
                    act.kind == "BUILD_SHIP"
                    and AI_RAID_CARGO_TAG not in rsn_s
                    and (catalog.safe_optional_int(act.target_id, None) == 16 or "starbase" in rsn_low)
                )
            )
            if not is_prog_step:
                continue
            mult = max(1, _safe_strategy_int(act.target_level, 1)) if act.kind == "BUILD_SHIP" else 1
            step_cost = Resources(
                pig_iron=max(0, act.cost.pig_iron) * mult,
                metal=max(0, act.cost.metal) * mult,
                kryptonite=max(0, act.cost.kryptonite) * mult,
                spice=max(0, act.cost.spice) * mult,
            )
            overlaps = (
                (rc_total.pig_iron > 0 and step_cost.pig_iron > 0)
                or (rc_total.metal > 0 and step_cost.metal > 0)
                or (rc_total.kryptonite > 0 and step_cost.kryptonite > 0)
                or (rc_total.spice > 0 and step_cost.spice > 0)
            )
            if not overlaps or planet is None:
                continue
            combined = Resources(
                pig_iron=rc_total.pig_iron + step_cost.pig_iron,
                metal=rc_total.metal + step_cost.metal,
                kryptonite=rc_total.kryptonite + step_cost.kryptonite,
                spice=rc_total.spice + step_cost.spice,
            )
            if not planet.resources.can_afford(combined):
                actions[idx] = replace(
                    act,
                    executable_now=False,
                    reason=f"{act.reason} [Hold: saving resources for P1 Raid cargo target]",
                    action_href=None,
                )
