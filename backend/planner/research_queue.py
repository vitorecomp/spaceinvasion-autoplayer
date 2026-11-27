"""Numbered Class A/B research queue, value function, resource re-prioritization, and lab-share rule."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import time

from backend.core import catalog
from backend.core.account_end import resolve_remaining_end_hours
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.hostile_alerts import resolve_starbase_hub_planet_id
from backend.core.model import GameState, PlanetState, PlannedAction, Resources, normalize_planet_type
from backend.planner import research_program
from backend.planner._lab_upgrade_defer import (
    allow_research_without_offer,
    next_planned_lab_upgrade_eta_seconds,
    select_when_first_ready,
)
from backend.planner._lab_upgrade_defer import (
    fmt_dur_short as _fmt_dur_short,
)
from backend.planner._merchant_inflow import planet_net_inflow_24h
from backend.planner._research_unlocks import (
    RunningResearchJob,
    UnlockSpec,
    collect_required_research_targets,
    format_running_research_reason,
    resolve_running_research_job,
    topological_order_class_a,
)
from backend.planner._space_pass_rewards import needed_research_seconds_for_hold

URPLASMA_EXTRACTION_ID: int = 16
URPLASMA_EXTRACTION_KEY: str = "r16"
URPLASMA_EXTRACTION_MIN_LAB: int = 10
DEFAULT_URPLASMA_DURATION_S: float = 26.0 * 3600.0
DEFAULT_MAX_IDLE_MINUTES: float = 10.0
DEFAULT_LAB_UPGRADE_DEFER_HOURS: float = 24.0
MAX_DETOUR_WAIT_ETA_S: float = 2.0 * 3600.0

# 15-year net Starbase horizon values from optimizer (#921) & fleet study (#928).
# Kept isolated inside `research_value()` so updated study tables drop in without touching the rule.
_OPTIMIZER_NET_SB: Mapping[str, Mapping[int, float]] = {
    "r1": {14: 61966.0, 15: 60477.0, 16: 61133.0, 17: 59712.0, 18: 58677.0, 19: 47293.0},
    "r2": {12: 8375.0, 13: 5686.0, 14: 4639.0, 15: 5473.0, 16: 973.0, 17: 2648.0},
}
_VALUED_ENGINE_KEYS: tuple[str, ...] = ("r5", "r4")  # r5=Diffusion engine, r4=Rocket engine


@dataclass(frozen=True)
class ResearchQueueEntry:
    """Single numbered entry in the ordered Research Lab queue."""

    position: int
    research_key: str
    target_id: int
    research_name: str
    target_level: int
    lab_seconds: float
    cost: Resources
    value: float
    value_per_lab_hour: float
    entry_class: str  # "A" (required unlock), "B" (valued), or "U" (active extraction)
    state: str  # "running", "next", "waiting_resources", "blocked"
    missing: Resources
    resource_eta_seconds: float | None
    reason: str
    can_start_now: bool = False
    action_href: str | None = None
    value_basis: str = ""
    finish_ts: float | None = None


def _fmt_missing(missing: Resources) -> str:
    parts: list[str] = []
    for amt, label in (
        (missing.pig_iron, "Pig iron"),
        (missing.metal, "Metal"),
        (missing.kryptonite, "Kryptonite"),
        (missing.spice, "Spice"),
    ):
        if amt > 0:
            parts.append(f"{amt:,} {label}")
    return ", ".join(parts)


def research_value(
    research_key: str,
    level: int,
    state: GameState,
    *,
    planned_research_rows: Sequence[Mapping[str, object]] | None = None,
    lab_planet: PlanetState | None = None,
    live_duration_seconds: float | None = None,
    speedup_factor: float | None = None,
) -> tuple[float, str]:
    """Return `(net_starbases_over_horizon, basis)` for `(research_key, level)` (isolated single source)."""
    _ = (state, lab_planet, live_duration_seconds, speedup_factor)
    rk = str(research_key or "").strip()
    lvl = max(1, int(level))
    for row in planned_research_rows or ():
        if not isinstance(row, Mapping):
            continue
        if str(row.get("key") or "").strip() != rk:
            continue
        if str(row.get("set_by") or "").strip().lower() != "horizon optimizer":
            continue
        planned_lvl = coerce_int(row.get("planned_level"), 0)
        if lvl <= planned_lvl:
            for val_k in ("net_sb", "net_delta_sb", "value_sb"):
                raw_v = row.get(val_k)
                if raw_v is not None and not isinstance(raw_v, bool):
                    fv = coerce_finite_float(raw_v, 0.0)
                    if fv > 0.0:
                        return fv, "horizon optimizer"
            known = _OPTIMIZER_NET_SB.get(rk, {})
            if lvl in known:
                return float(known[lvl]), "horizon optimizer"
            if rk == "r2":
                return max(500.0, 9000.0 * (0.78 ** max(0, lvl - 12))), "horizon optimizer"
            return max(5000.0, 62000.0 * (0.95 ** max(0, lvl - 14))), "horizon optimizer"

    if rk in _VALUED_ENGINE_KEYS:
        levels = (catalog.RESEARCH_BY_ID.get(rk) or {}).get("levels")
        row_lvl = levels.get(lvl) if isinstance(levels, Mapping) else None
        base_s = coerce_finite_float(row_lvl.get("base_time_s") if isinstance(row_lvl, Mapping) else None, 0.0)
        if 0.0 < base_s <= catalog.RESEARCH_SPEEDUP_MAX_BASE_SECONDS:
            if rk == "r5":
                return round(max(400.0, 2192.0 * (0.95 ** max(0, lvl - 9))), 1), "study 15y net SB (under 100d cliff)"
            return round(max(50.0, 125.0 * (0.95 ** max(0, lvl - 9))), 1), "study 15y net SB (under 100d cliff)"
    return 0.0, ""


def _offer_by_rkey(state: GameState) -> dict[str, object]:
    out: dict[str, object] = {}
    for off in state.research_offers or ():
        rk = str(getattr(off, "research_key", "") or "").strip()
        if rk:
            out[rk] = off
    return out


def _offer_duration_seconds(offer: object | None, target_level: int) -> float | None:
    if offer is None:
        return None
    if coerce_int(getattr(offer, "target_level", target_level), target_level) != target_level:
        return None
    raw = coerce_finite_float(getattr(offer, "duration_seconds", 0.0), 0.0)
    return raw if raw > 0.0 else None


def _reserved_resources_on_lab(lab_planet_id: int, existing_plan: Sequence[PlannedAction]) -> Resources:
    pig = met = kry = spi = 0
    for act in existing_plan or ():
        if act.planet_id != lab_planet_id or act.priority not in ("P0", "P1"):
            continue
        if act.kind not in ("BUILD", "BUILD_SHIP", "WAIT_RESOURCES"):
            continue
        scale = max(1, coerce_int(act.target_level, 1)) if act.kind == "BUILD_SHIP" else 1
        pig += max(0, coerce_int(act.cost.pig_iron, 0)) * scale
        met += max(0, coerce_int(act.cost.metal, 0)) * scale
        kry += max(0, coerce_int(act.cost.kryptonite, 0)) * scale
        spi += max(0, coerce_int(act.cost.spice, 0)) * scale
    return Resources(pig, met, kry, spi)


def _compute_resource_eta_seconds(
    missing: Resources,
    rates_hr: Mapping[str, object],
) -> float | None:
    if missing.is_zero():
        return 0.0
    etas: list[float] = []
    for amt, rate_key in (
        (missing.pig_iron, "pig_iron_per_hr"),
        (missing.metal, "metal_per_hr"),
        (missing.kryptonite, "kryptonite_per_hr"),
        (missing.spice, "spice_per_hr"),
    ):
        if amt <= 0:
            continue
        r_hr = coerce_finite_float(rates_hr.get(rate_key), 0.0)
        if r_hr <= 0.0:
            return None
        etas.append((float(amt) / r_hr) * 3600.0)
    return max(etas) if etas else 0.0


def _collect_class_b_levels(
    state: GameState,
    config: object,
    *,
    planned_research_rows: Sequence[Mapping[str, object]] | None,
    lab_b8: int,
    speedup: float,
    rem_end_h: float | None,
    offers_map: Mapping[str, object],
) -> dict[str, tuple[int, str]]:
    from backend.core.config import StrategyConfig
    from backend.planner.heuristics._opening_guards import pre_colony_research_gate
    from backend.planner.heuristics._queues import _active_research_increments

    if isinstance(config, StrategyConfig):
        pre_col_lock, _allowed = pre_colony_research_gate(state, config, _active_research_increments(state))
        if pre_col_lock:
            return {}
    goals: dict[str, tuple[int, str]] = {}
    for row in planned_research_rows or ():
        if not isinstance(row, Mapping):
            continue
        if str(row.get("set_by") or "").strip().lower() != "horizon optimizer":
            continue
        rk = str(row.get("key") or "").strip()
        lvl = coerce_int(row.get("planned_level"), 0)
        cur = max(0, coerce_int((state.researches or {}).get(rk, 0), 0))
        if rk in catalog.RESEARCH_BY_ID and lvl > cur:
            goals[rk] = (lvl, f"Horizon optimizer L{lvl}")

    for rk in _VALUED_ENGINE_KEYS:
        cur = max(0, coerce_int((state.researches or {}).get(rk, 0), 0))
        max_under_cliff = cur
        for lvl in range(cur + 1, 40):
            levels = (catalog.RESEARCH_BY_ID.get(rk) or {}).get("levels")
            row_lvl = levels.get(lvl) if isinstance(levels, Mapping) else None
            base_s = coerce_finite_float(row_lvl.get("base_time_s") if isinstance(row_lvl, Mapping) else None, 0.0)
            if base_s <= 0.0 or base_s > catalog.RESEARCH_SPEEDUP_MAX_BASE_SECONDS:
                break
            dur_s = _offer_duration_seconds(offers_map.get(rk), lvl) if lvl == cur + 1 else None
            dur_h = (dur_s / 3600.0) if dur_s else research_program.research_level_hours(lab_b8, speedup, rk, lvl)
            if rem_end_h is not None and dur_h > rem_end_h:
                break
            max_under_cliff = lvl
        if max_under_cliff > cur:
            prev_lvl, prev_why = goals.get(rk, (cur, ""))
            if max_under_cliff > prev_lvl:
                goals[rk] = (max_under_cliff, prev_why or "Engine <= 100d cliff")
    return goals


def _evaluate_available_offer(
    *,
    rkey: str,
    tid: int,
    r_name: str,
    lvl: int,
    dur_s: float,
    cost: Resources,
    val: float,
    vph: float,
    entry_class: str,
    val_basis: str,
    base_reason: str,
    avail: Resources,
    rates_hr: Mapping[str, object],
    live_off: object | None,
    resolved_off: object | None,
    has_active_offers: bool,
    can_reach_lab: bool,
    allow_without_offer: bool,
    running_rk: str | None,
) -> ResearchQueueEntry:
    miss = avail.missing(cost)
    if not miss.is_zero():
        eta_s = _compute_resource_eta_seconds(miss, rates_hr)
        eta_txt = _fmt_dur_short(eta_s) if eta_s is not None else "unknown"
        return ResearchQueueEntry(
            position=0,
            research_key=rkey,
            target_id=tid,
            research_name=r_name,
            target_level=lvl,
            lab_seconds=round(dur_s, 1),
            cost=cost,
            value=round(val, 2),
            value_per_lab_hour=round(vph, 2),
            entry_class=entry_class,
            state="waiting_resources",
            missing=miss,
            resource_eta_seconds=round(eta_s, 1) if eta_s is not None else None,
            reason=f"Needs {_fmt_missing(miss)}, ETA {eta_txt}",
            can_start_now=False,
            value_basis=val_basis,
        )
    m_off = live_off if has_active_offers else resolved_off
    offer_href_ready = bool(m_off is not None and getattr(m_off, "can_research", False))
    if (
        has_active_offers
        and running_rk is None
        and (live_off is None or (not allow_without_offer and not offer_href_ready))
    ):
        why_blk = (
            "Unavailable" if live_off is None else (str(getattr(live_off, "status_text", "") or "") or "Unavailable")
        )
        return ResearchQueueEntry(
            position=0,
            research_key=rkey,
            target_id=tid,
            research_name=r_name,
            target_level=lvl,
            lab_seconds=round(dur_s, 1),
            cost=cost,
            value=round(val, 2),
            value_per_lab_hour=round(vph, 2),
            entry_class=entry_class,
            state="blocked",
            missing=Resources(),
            resource_eta_seconds=None,
            reason=f"{why_blk} · {base_reason}",
            can_start_now=False,
            value_basis=val_basis,
        )
    href = (
        str(getattr(m_off, "research_href", "") or "") or None
        if (offer_href_ready and getattr(m_off, "research_href", None))
        else None
    )
    can_start = bool(
        can_reach_lab and running_rk is None and (allow_without_offer or (has_active_offers and offer_href_ready))
    )
    reason_out = base_reason if can_reach_lab else f"{base_reason} (multi-planet disabled)"
    return ResearchQueueEntry(
        position=0,
        research_key=rkey,
        target_id=tid,
        research_name=r_name,
        target_level=lvl,
        lab_seconds=round(dur_s, 1),
        cost=cost,
        value=round(val, 2),
        value_per_lab_hour=round(vph, 2),
        entry_class=entry_class,
        state="next",
        missing=Resources(),
        resource_eta_seconds=0.0,
        reason=reason_out,
        can_start_now=can_start,
        action_href=href if can_start else None,
        value_basis=val_basis,
    )


def _make_step_entry(
    *,
    state: GameState,
    lab_planet: PlanetState,
    avail: Resources,
    rates_hr: Mapping[str, object],
    offers_map: Mapping[str, object],
    has_active_offers: bool,
    can_reach_lab: bool,
    allow_without_offer: bool,
    running: RunningResearchJob,
    rkey: str,
    lvl: int,
    entry_class: str,
    val: float,
    val_basis: str,
    base_reason: str,
    lab_b8: int,
    speedup: float,
    rem_end_h: float | None,
) -> ResearchQueueEntry | None:
    cur_lvl = max(0, coerce_int((state.researches or {}).get(rkey, 0), 0))
    r_name = str((catalog.RESEARCH_BY_ID.get(rkey) or {}).get("name") or rkey)
    tid = int(rkey[1:])
    live_off = offers_map.get(rkey) if lvl == cur_lvl + 1 else None
    live_s = _offer_duration_seconds(live_off, lvl)
    dur_s = live_s if live_s is not None else research_program.research_level_hours(lab_b8, speedup, rkey, lvl) * 3600.0
    if rem_end_h is not None and (dur_s / 3600.0) > rem_end_h:
        return None
    cost, resolved_off = research_program.resolve_program_step_cost(state, lab_planet, rkey, lvl)
    if lvl > cur_lvl + 1:
        cost = research_program.research_wiki_cost(rkey, lvl)
    vph = (val / max(1e-6, dur_s / 3600.0)) if val > 0.0 else 0.0
    if running.rkey == rkey and running.target_level == lvl:
        return ResearchQueueEntry(
            position=0,
            research_key=rkey,
            target_id=tid,
            research_name=r_name,
            target_level=lvl,
            lab_seconds=round(running.remaining_seconds or dur_s, 1),
            cost=cost,
            value=round(val, 2),
            value_per_lab_hour=round(vph, 2),
            entry_class=entry_class,
            state="running",
            missing=Resources(),
            resource_eta_seconds=None,
            reason=format_running_research_reason(running.finish_ts, base_reason),
            can_start_now=False,
            value_basis=val_basis,
            finish_ts=running.finish_ts,
        )
    unmet = catalog.missing_prerequisites("research", rkey, buildings=lab_planet.buildings, researches=state.researches)
    if lvl > cur_lvl + 1 or unmet:
        why = (
            f"Requires {unmet[0]['name']} {unmet[0]['current']}/{unmet[0]['required']}"
            if unmet
            else f"After {r_name} {lvl - 1}"
        )
        return ResearchQueueEntry(
            position=0,
            research_key=rkey,
            target_id=tid,
            research_name=r_name,
            target_level=lvl,
            lab_seconds=round(dur_s, 1),
            cost=cost,
            value=round(val, 2),
            value_per_lab_hour=round(vph, 2),
            entry_class=entry_class,
            state="blocked",
            missing=Resources(),
            resource_eta_seconds=None,
            reason=f"{why} · {base_reason}",
            can_start_now=False,
            value_basis=val_basis,
        )
    return _evaluate_available_offer(
        rkey=rkey,
        tid=tid,
        r_name=r_name,
        lvl=lvl,
        dur_s=dur_s,
        cost=cost,
        val=val,
        vph=vph,
        entry_class=entry_class,
        val_basis=val_basis,
        base_reason=base_reason,
        avail=avail,
        rates_hr=rates_hr,
        live_off=live_off,
        resolved_off=resolved_off,
        has_active_offers=has_active_offers,
        can_reach_lab=can_reach_lab,
        allow_without_offer=allow_without_offer,
        running_rk=running.rkey,
    )


def _order_class_b(class_b_raw: Sequence[ResearchQueueEntry]) -> list[ResearchQueueEntry]:
    by_rk: dict[str, list[ResearchQueueEntry]] = {}
    for eb in class_b_raw:
        by_rk.setdefault(eb.research_key, []).append(eb)
    for bucket in by_rk.values():
        bucket.sort(key=lambda e: e.target_level)
    ordered: list[ResearchQueueEntry] = []
    while by_rk:
        front_rk = min(
            by_rk,
            key=lambda rk: (
                -by_rk[rk][0].value_per_lab_hour,
                by_rk[rk][0].lab_seconds,
                by_rk[rk][0].target_id,
                by_rk[rk][0].target_level,
            ),
        )
        ordered.append(by_rk[front_rk].pop(0))
        if not by_rk[front_rk]:
            by_rk.pop(front_rk)
    return ordered


def _number_queue_entries(
    class_a_ordered: Sequence[ResearchQueueEntry],
    class_b_ordered: Sequence[ResearchQueueEntry],
    *,
    running: RunningResearchJob,
) -> list[ResearchQueueEntry]:
    all_raw = [*class_a_ordered, *class_b_ordered]
    head: list[ResearchQueueEntry] = []
    if running.rkey is not None and not any(e.state == "running" for e in all_raw):
        is_u = running.rkey == URPLASMA_EXTRACTION_KEY
        head.append(
            ResearchQueueEntry(
                position=1,
                research_key=running.rkey,
                target_id=running.target_id or (URPLASMA_EXTRACTION_ID if is_u else 0),
                research_name=running.name or ("Urplasma-extraction" if is_u else running.rkey),
                target_level=running.target_level or 1,
                lab_seconds=round(
                    running.remaining_seconds
                    or running.duration_seconds
                    or (DEFAULT_URPLASMA_DURATION_S if is_u else 0.0),
                    1,
                ),
                cost=Resources(),
                value=0.0,
                value_per_lab_hour=0.0,
                entry_class="U" if is_u else "B",
                state="running",
                missing=Resources(),
                resource_eta_seconds=None,
                reason=format_running_research_reason(running.finish_ts, "+10 UP" if is_u else "Active queue"),
                can_start_now=False,
                value_basis="urplasma ledger" if is_u else "active queue",
                finish_ts=running.finish_ts,
            )
        )
    ordered = [*head, *(e for e in all_raw if e.state == "running"), *(e for e in all_raw if e.state != "running")]
    return [ResearchQueueEntry(**{**entry.__dict__, "position": idx}) for idx, entry in enumerate(ordered, 1)]


def _collect_entries_for_queue(
    state: GameState,
    config: object,
    *,
    lab_planet: PlanetState,
    avail: Resources,
    rates_hr: Mapping[str, object],
    offers_map: Mapping[str, object],
    has_active_offers: bool,
    can_reach_lab: bool,
    allow_without_offer: bool,
    running: RunningResearchJob,
    planned_research_rows: Sequence[Mapping[str, object]] | None,
    lab_b8: int,
    speedup: float,
    rem_end_h: float | None,
    now_ts: float | None,
) -> tuple[list[ResearchQueueEntry], list[ResearchQueueEntry]]:
    unlock_specs: dict[str, UnlockSpec] = collect_required_research_targets(
        state, config, lab_planet=lab_planet, planned_research_rows=planned_research_rows, now_ts=now_ts
    )
    class_b_goals = _collect_class_b_levels(
        state,
        config,
        planned_research_rows=planned_research_rows,
        lab_b8=lab_b8,
        speedup=speedup,
        rem_end_h=rem_end_h,
        offers_map=offers_map,
    )
    seen: set[tuple[str, int]] = set()
    class_a: list[ResearchQueueEntry] = []
    for rk, spec in unlock_specs.items():
        cur_lvl = max(0, coerce_int((state.researches or {}).get(rk, 0), 0))
        for lvl in range(cur_lvl + 1, spec.goal_level + 1):
            seen.add((rk, lvl))
            e = _make_step_entry(
                state=state,
                lab_planet=lab_planet,
                avail=avail,
                rates_hr=rates_hr,
                offers_map=offers_map,
                has_active_offers=has_active_offers,
                can_reach_lab=can_reach_lab,
                allow_without_offer=allow_without_offer,
                running=running,
                rkey=rk,
                lvl=lvl,
                entry_class="A",
                val=spec.weight,
                val_basis=spec.reason,
                base_reason=spec.reason,
                lab_b8=lab_b8,
                speedup=speedup,
                rem_end_h=rem_end_h,
            )
            if e is not None:
                class_a.append(e)
    class_b: list[ResearchQueueEntry] = []
    for rk, (goal_lvl, b_reason) in class_b_goals.items():
        cur_lvl = max(0, coerce_int((state.researches or {}).get(rk, 0), 0))
        for lvl in range(cur_lvl + 1, goal_lvl + 1):
            if (rk, lvl) in seen:
                continue
            live_s = _offer_duration_seconds(offers_map.get(rk), lvl) if lvl == cur_lvl + 1 else None
            val, basis = research_value(
                rk,
                lvl,
                state,
                planned_research_rows=planned_research_rows,
                lab_planet=lab_planet,
                live_duration_seconds=live_s,
                speedup_factor=speedup,
            )
            if val <= 0.0:
                continue
            seen.add((rk, lvl))
            e = _make_step_entry(
                state=state,
                lab_planet=lab_planet,
                avail=avail,
                rates_hr=rates_hr,
                offers_map=offers_map,
                has_active_offers=has_active_offers,
                can_reach_lab=can_reach_lab,
                allow_without_offer=allow_without_offer,
                running=running,
                rkey=rk,
                lvl=lvl,
                entry_class="B",
                val=val,
                val_basis=basis,
                base_reason=b_reason,
                lab_b8=lab_b8,
                speedup=speedup,
                rem_end_h=rem_end_h,
            )
            if e is not None:
                class_b.append(e)
    return class_a, class_b


def _resolve_lab_inflow_hourly_rates(
    state: GameState,
    config: object,
    lab_planet: PlanetState,
    *,
    now_ts: float | None,
) -> dict[str, float]:
    ref_ts = float(now_ts) if now_ts is not None else coerce_finite_float(state.timestamp, 0.0)
    local_24 = planet_net_inflow_24h(state, lab_planet, ref_ts=ref_ts)
    rates = {
        "pig_iron_per_hr": coerce_finite_float(local_24.get("pig_iron"), 0.0) / 24.0,
        "metal_per_hr": max(0.0, coerce_finite_float(local_24.get("metal"), 0.0) / 24.0),
        "kryptonite_per_hr": max(0.0, coerce_finite_float(local_24.get("kryptonite"), 0.0) / 24.0),
        "spice_per_hr": max(0.0, coerce_finite_float(local_24.get("spice"), 0.0) / 24.0),
    }
    hub_pid = resolve_starbase_hub_planet_id(state)
    convoy_on = (
        hub_pid is not None
        and int(lab_planet.planet_id) == int(hub_pid)
        and bool(getattr(config, "allow_multi_planet", True))
        and bool(getattr(config, "allow_transport", True))
        and bool(getattr(config, "hub_convoy_enabled", True))
    )
    if convoy_on:
        for p in state.planets or ():
            if int(p.planet_id) == int(lab_planet.planet_id) or normalize_planet_type(p) == "raid":
                continue
            col_24 = planet_net_inflow_24h(state, p, ref_ts=ref_ts)
            for src_k, rate_k in (
                ("metal", "metal_per_hr"),
                ("kryptonite", "kryptonite_per_hr"),
                ("spice", "spice_per_hr"),
            ):
                rates[rate_k] += max(0.0, coerce_finite_float(col_24.get(src_k), 0.0) / 24.0)
    return rates


def build_research_queue(
    state: GameState,
    config: object,
    *,
    planned_research_rows: Sequence[Mapping[str, object]] | None = None,
    existing_plan: Sequence[PlannedAction] = (),
    now_ts: float | None = None,
) -> list[ResearchQueueEntry]:
    """Return the pure ordered, numbered Class A/B research queue for `state`."""
    if not bool(getattr(config, "allow_research", True)):
        return []
    lab_planet = research_program.select_lab_planet(state)
    if lab_planet is None or lab_planet.building_level(8) < 1:
        return []
    rem_end_h = resolve_remaining_end_hours(state, config, now_ts=now_ts)
    if rem_end_h is not None and rem_end_h <= 0.0:
        return []
    active_p = state.active_planet()
    is_lab_active = active_p is not None and int(lab_planet.planet_id) == int(active_p.planet_id)
    allow_multi = bool(getattr(config, "allow_multi_planet", True))
    can_reach_lab = is_lab_active or allow_multi
    allow_without_offer = allow_research_without_offer(
        state, config, is_lab_active=is_lab_active, allow_multi=allow_multi
    )
    offers_map = _offer_by_rkey(state) if is_lab_active else {}
    lab_b8 = max(1, lab_planet.building_level(8))
    speedup = max(0.1, coerce_finite_float(state.speedup_factor, 1.0))
    reserved = _reserved_resources_on_lab(int(lab_planet.planet_id), existing_plan)
    avail = Resources(
        max(0, lab_planet.resources.pig_iron - reserved.pig_iron),
        max(0, lab_planet.resources.metal - reserved.metal),
        max(0, lab_planet.resources.kryptonite - reserved.kryptonite),
        max(0, lab_planet.resources.spice - reserved.spice),
    )
    running = resolve_running_research_job(state, now_ts=now_ts)
    class_a_raw, class_b_raw = _collect_entries_for_queue(
        state,
        config,
        lab_planet=lab_planet,
        avail=avail,
        rates_hr=_resolve_lab_inflow_hourly_rates(state, config, lab_planet, now_ts=now_ts),
        offers_map=offers_map,
        has_active_offers=is_lab_active and bool(state.research_offers),
        can_reach_lab=can_reach_lab,
        allow_without_offer=allow_without_offer,
        running=running,
        planned_research_rows=planned_research_rows,
        lab_b8=lab_b8,
        speedup=speedup,
        rem_end_h=rem_end_h,
        now_ts=now_ts,
    )
    return _number_queue_entries(
        topological_order_class_a(class_a_raw),
        _order_class_b(class_b_raw),
        running=running,
    )


def select_normal_research_candidate(
    queue: Sequence[ResearchQueueEntry],
    *,
    max_idle_minutes: float = DEFAULT_MAX_IDLE_MINUTES,
    space_pass_status: Mapping[str, object] | None = None,
    next_higher_lab_eta_s: float | None = None,
    lab_upgrade_defer_hours: float = DEFAULT_LAB_UPGRADE_DEFER_HOURS,
    now_ts: float | None = None,
) -> tuple[ResearchQueueEntry | None, ResearchQueueEntry | None, float | None, str]:
    """Apply resource re-prioritization, lab-upgrade deferral, and idle wait over ``queue``.

    Returns `(picked_entry, waiting_blocker, wait_seconds, decision_reason)`.
    """
    if not queue:
        return None, None, None, "queue empty"
    eff_now = float(now_ts) if now_ts is not None else time.time()
    idle_limit_s = max(0.0, float(max_idle_minutes)) * 60.0
    needed_hold_s = needed_research_seconds_for_hold(space_pass_status, now_ts=eff_now, include_pre_window=True)

    unblocked = [e for e in queue if e.state in ("next", "waiting_resources")]
    if not unblocked:
        return None, None, None, "all queue entries blocked"

    first_unblocked = unblocked[0]
    if first_unblocked.state == "next":
        return select_when_first_ready(
            unblocked,
            needed_hold_s=needed_hold_s,
            next_higher_lab_eta_s=next_higher_lab_eta_s,
            lab_upgrade_defer_hours=lab_upgrade_defer_hours,
            fmt_dur_fn=_fmt_dur_short,
        )

    # #1 (first unblocked) is `waiting_resources`. Find the first startable entry that passes the 4x detour bound.
    wait_eta = first_unblocked.resource_eta_seconds
    for cand in unblocked[1:]:
        if cand.state != "next":
            continue
        allowed_jump = wait_eta is None or wait_eta > MAX_DETOUR_WAIT_ETA_S or cand.lab_seconds <= 4.0 * wait_eta
        if allowed_jump:
            miss_txt = _fmt_missing(first_unblocked.missing)
            eta_txt = _fmt_dur_short(wait_eta)
            return (
                cand,
                first_unblocked,
                None,
                (
                    f"#{first_unblocked.position} {first_unblocked.research_name} {first_unblocked.target_level} "
                    f"waits for {miss_txt}, {eta_txt} -> "
                    f"#{cand.position} {cand.research_name} {cand.target_level} started"
                ),
            )

    if wait_eta is not None and wait_eta <= idle_limit_s:
        miss_txt = _fmt_missing(first_unblocked.missing)
        return (
            None,
            first_unblocked,
            wait_eta,
            (
                f"Waiting {wait_eta / 60.0:.1f}m (<= {max_idle_minutes:g}m limit) for "
                f"#{first_unblocked.position} {first_unblocked.research_name} {first_unblocked.target_level} ({miss_txt})"
            ),
        )
    return (
        None,
        first_unblocked,
        wait_eta,
        (
            f"No startable detour within 4x ETA for #{first_unblocked.position} "
            f"{first_unblocked.research_name} {first_unblocked.target_level}"
        ),
    )


__all__ = [
    "DEFAULT_LAB_UPGRADE_DEFER_HOURS",
    "DEFAULT_MAX_IDLE_MINUTES",
    "DEFAULT_URPLASMA_DURATION_S",
    "MAX_DETOUR_WAIT_ETA_S",
    "ResearchQueueEntry",
    "build_research_queue",
    "next_planned_lab_upgrade_eta_seconds",
    "research_value",
    "select_normal_research_candidate",
]
