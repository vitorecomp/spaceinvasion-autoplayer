"""Balanced Urplasma-extraction (`id=16`) & Config Optimizer lab-share research rule."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import time

from backend.core import catalog
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.model import (
    GameState,
    PlanetState,
    PlannedAction,
    Resources,
    extract_in_flight_colonize_coords,
    normalize_planet_type,
)
from backend.core.planet_limit import resolve_effective_max_planets
from backend.planner import research_program, starbase_program
from backend.planner._space_pass_rewards import (
    active_research_remaining_seconds,
    needed_research_seconds_for_hold,
)
from backend.planner._spy_safety_research import (
    SPY_SAFETY_REASON_PREFIX,
    plan_spy_safety_research_action,
    spy_safety_research_needed,
)
from backend.planner._urplasma_co import (
    VALUED_ENGINE_KEYS,
    VALUED_ENGINE_MAX_HOURS,
    compute_hub_research_reserve_costs,
    entry_to_planned_research_action,
    rank_valued_normal_research_candidates,
    select_valued_normal_research_action,
)
from backend.planner._urplasma_co import (
    select_planned_co_research_action as select_planned_co_research_action,
)
from backend.planner.research_queue import (
    DEFAULT_LAB_UPGRADE_DEFER_HOURS,
    DEFAULT_MAX_IDLE_MINUTES,
    DEFAULT_URPLASMA_DURATION_S,
    ResearchQueueEntry,
    build_research_queue,
    next_planned_lab_upgrade_eta_seconds,
    select_normal_research_candidate,
)

URPLASMA_EXTRACTION_ID: int = 16
URPLASMA_EXTRACTION_KEY: str = "r16"
URPLASMA_EXTRACTION_SLUG: str = "urplasma-extraction"
URPLASMA_EXTRACTION_NAME: str = "Urplasma-extraction"
URPLASMA_EXTRACTION_MIN_LAB_LEVEL: int = 10
URPLASMA_EXTRACTION_REWARD_UP: int = 10
URPLASMA_RESEARCH_REASON_PREFIX: str = "Urplasma-extraction:"
DEFAULT_URPLASMA_LAB_SHARE: float = 0.30

_REQUIRED_REASON_PREFIXES: tuple[str, ...] = (
    research_program.RESEARCH_PROGRAM_REASON_PREFIX,
    SPY_SAFETY_REASON_PREFIX,
    "Tutorial",
    "Unlock prerequisite for",
)


def resolve_urplasma_lab_share(config: object) -> float:
    """Return bounded `[0.0, 1.0]` `research_urplasma_lab_share` from `config`."""
    raw = getattr(config, "research_urplasma_lab_share", DEFAULT_URPLASMA_LAB_SHARE)
    return max(0.0, min(1.0, coerce_finite_float(raw, DEFAULT_URPLASMA_LAB_SHARE)))


def _research_offer_by_id(state: GameState, target_id: int) -> object | None:
    for offer in state.research_offers or ():
        if coerce_int(getattr(offer, "research_id", 0), 0) == target_id:
            return offer
    return None


def _has_open_tutorial_research_unlock(state: GameState) -> bool:
    tut = state.tutorial
    if tut is None or tut.can_complete:
        return False
    for task in tut.tasks or ():
        if task.completed:
            continue
        if task.category == "research":
            return True
        if task.category == "ship" and task.building_id is not None:
            sid = coerce_int(task.building_id, 0)
            s_info = catalog.resolve_unit("ships", f"s{sid}") if sid > 0 else None
            unmet = (
                catalog.missing_prerequisites(
                    "ships", str(s_info.get("slug") or ""), buildings={}, researches=state.researches or {}
                )
                if isinstance(s_info, Mapping)
                else ()
            )
            if any(m.get("category") == "research" for m in unmet):
                return True
        if task.category == "milestone":
            desc_l = str(task.description or "").lower()
            if any(tok in desc_l for tok in ("coloniz", "fight", "attack", "combat", "battle", "escape", "flucht")):
                return True
    return False


def has_pending_colony_ship_research_unlock(state: GameState, config: object) -> bool:
    """Return True when multi-planet colonization is enabled and `Colony ship` (`r4 >= 8`) is still locked."""
    rs_map = state.raid_stats if isinstance(state.raid_stats, Mapping) else {}
    raw_uni = rs_map.get("universe_status")
    raw_cap = rs_map.get("refusal_cap")
    max_p = resolve_effective_max_planets(
        config,
        universe_status=raw_uni if isinstance(raw_uni, Mapping) else None,
        refusal_cap=(
            raw_cap
            if (isinstance(raw_cap, Mapping) or (isinstance(raw_cap, int) and not isinstance(raw_cap, bool)))
            else None
        ),
    )
    if max_p <= 1:
        return False
    planets = tuple(state.planets or ())
    non_raid = [p for p in planets if normalize_planet_type(p.planet_type) != "raid"]
    normal_cnt = sum(1 for p in non_raid if normalize_planet_type(p.planet_type) == "normal")
    raw_targets = getattr(config, "shipyard_targets", None)
    col_target = coerce_int(raw_targets.get("colony-ship", 0), 0) if isinstance(raw_targets, Mapping) else 0
    tut = state.tutorial
    tut_col = bool(
        tut is not None
        and not tut.can_complete
        and any(not t.completed and "coloniz" in str(t.description or "").lower() for t in (tut.tasks or ()))
    )
    if not (bool(getattr(config, "allow_colonize", False)) or col_target > 0 or tut_col):
        return False
    r4_lvl = max(0, coerce_int((state.researches or {}).get("r4", 0), 0))
    has_s8 = any(coerce_int((p.ships or {}).get("s8", 0), 0) > 0 for p in planets) or bool(
        extract_in_flight_colonize_coords(state)
    )
    return r4_lvl < 8 and normal_cnt < 2 and not has_s8


def _plan_contains_required_unlock_research(existing_plan: Sequence[PlannedAction]) -> bool:
    for act in existing_plan or ():
        if act.kind != "RESEARCH":
            continue
        rsn = str(act.reason or "")
        if (
            rsn.startswith(_REQUIRED_REASON_PREFIXES)
            or "unlocks Colony ship" in rsn
            or "unlocks Imperial starbase" in rsn
        ):
            return True
    return False


def resolve_required_unlock_research_action(
    state: GameState,
    config: object,
    *,
    lab_planet: PlanetState | None = None,
    existing_plan: Sequence[PlannedAction] = (),
    now_ts: float | None = None,
) -> tuple[bool, PlannedAction | None]:
    """Return `(required_pending, action_or_none)` for mandatory program/unlock researches."""
    if _plan_contains_required_unlock_research(existing_plan):
        return True, None
    prog_act = research_program.plan_program_research_action(
        state, config, research_queue_busy=False, lab_planet=lab_planet, now_ts=now_ts
    )
    if prog_act is not None:
        return True, prog_act
    if research_program.program_blocks_other_research(state, config):
        return True, None
    if _has_open_tutorial_research_unlock(state):
        return True, None
    if has_pending_colony_ship_research_unlock(state, config):
        return True, None
    r15_lvl = max(0, coerce_int((state.researches or {}).get("r15", 0), 0))
    if r15_lvl < 2 and starbase_program.program_unlock_active(state, config):
        return True, None
    if spy_safety_research_needed(state):
        spy_act = plan_spy_safety_research_action(state, config, research_queue_busy=False, lab_planet=lab_planet)
        if spy_act is not None:
            return True, spy_act
    return False, None


def is_required_unlock_research_pending(
    state: GameState,
    config: object,
    *,
    lab_planet: PlanetState | None = None,
    existing_plan: Sequence[PlannedAction] = (),
) -> bool:
    """Return True when a required program/unlock research preempts `Urplasma-extraction`."""
    return resolve_required_unlock_research_action(state, config, lab_planet=lab_planet, existing_plan=existing_plan)[0]


def _build_extraction_action(
    state: GameState,
    config: object,
    *,
    lab: PlanetState,
    check_required: bool = True,
    existing_plan: Sequence[PlannedAction] = (),
    share_label: str = "",
) -> PlannedAction | None:
    if resolve_urplasma_lab_share(config) <= 0.0:
        return None
    if not bool(getattr(config, "allow_research", True)):
        return None
    if lab.building_level(8) < URPLASMA_EXTRACTION_MIN_LAB_LEVEL:
        return None
    if check_required and is_required_unlock_research_pending(
        state, config, lab_planet=lab, existing_plan=existing_plan
    ):
        return None

    allow_multi = bool(getattr(config, "allow_multi_planet", True))
    is_lab_active = state.active_planet_id is not None and int(lab.planet_id) == int(state.active_planet_id)
    is_remote_lab = state.active_planet_id is not None and int(lab.planet_id) != int(state.active_planet_id)
    offers = tuple(state.research_offers or ())
    offer_16 = _research_offer_by_id(state, URPLASMA_EXTRACTION_ID)
    if is_lab_active and offers and offer_16 is None:
        return None

    cur_lvl = max(0, coerce_int((state.researches or {}).get(URPLASMA_EXTRACTION_KEY, 0), 0))
    if offer_16 is not None:
        tgt_lvl = max(1, coerce_int(getattr(offer_16, "target_level", cur_lvl + 1), cur_lvl + 1))
        tname = str(getattr(offer_16, "name", "") or URPLASMA_EXTRACTION_NAME)
        can_exec = bool(getattr(offer_16, "can_research", False))
        raw_href = getattr(offer_16, "research_href", None)
        href = (str(raw_href) or None) if (can_exec and raw_href) else None
    else:
        tgt_lvl = max(1, cur_lvl + 1)
        tname = URPLASMA_EXTRACTION_NAME
        can_exec = not is_remote_lab or allow_multi
        href = None

    reason = f"{URPLASMA_RESEARCH_REASON_PREFIX} earn {URPLASMA_EXTRACTION_REWARD_UP} Urplasma{share_label}"
    if is_remote_lab and not allow_multi:
        reason = f"{reason} (multi-planet disabled)"
        can_exec = False

    return PlannedAction(
        priority="P1",
        kind="RESEARCH",
        planet_id=int(lab.planet_id),
        planet_coords=str(lab.coords or ""),
        target_id=URPLASMA_EXTRACTION_ID,
        target_name=tname,
        target_level=tgt_lvl,
        cost=Resources(),
        missing=Resources(),
        reason=reason,
        executable_now=can_exec,
        action_href=href,
    )


def plan_urplasma_research_action(
    state: GameState,
    config: object,
    *,
    research_queue_busy: bool | None = None,
    lab_planet: PlanetState | None = None,
    existing_plan: Sequence[PlannedAction] = (),
    now_ts: float | None = None,
) -> PlannedAction | None:
    """Return P1 `RESEARCH` for `Urplasma-extraction` (`id=16`) when enabled (`share > 0`) and eligible."""
    busy = (
        research_program.is_research_running(state, now_ts=now_ts)
        if research_queue_busy is None
        else bool(research_queue_busy)
    )
    if busy:
        return None
    lab = research_program.select_lab_planet(state) if lab_planet is None else lab_planet
    if lab is None:
        return None
    return _build_extraction_action(state, config, lab=lab, check_required=True, existing_plan=existing_plan)


def _ledger_seconds(ledger: Mapping[str, object] | None, target_share: float) -> tuple[float, float]:
    if not isinstance(ledger, Mapping):
        return 0.0, 0.0
    stored_share = ledger.get("target_share")
    if isinstance(stored_share, (int, float)) and not isinstance(stored_share, bool):
        if abs(float(stored_share) - target_share) > 1e-9:
            return 0.0, 0.0
    return (
        max(0.0, coerce_finite_float(ledger.get("u_seconds"), 0.0)),
        max(0.0, coerce_finite_float(ledger.get("r_seconds"), 0.0)),
    )


def _urplasma_owed_seconds(u_seconds: float, r_seconds: float, target_share: float) -> float:
    if target_share <= 0.0:
        return 0.0
    if target_share >= 1.0 - 1e-9:
        return float("inf")
    return (float(target_share) / (1.0 - float(target_share))) * max(0.0, float(r_seconds)) - max(0.0, float(u_seconds))


def should_pick_urplasma_extraction(
    u_seconds: float,
    r_seconds: float,
    target_share: float,
    *,
    next_run_seconds: float = DEFAULT_URPLASMA_DURATION_S,
) -> bool:
    """Return True iff Urplasma side is owed at least half of the next extraction run's duration."""
    if target_share <= 0.0:
        return False
    if target_share >= 1.0:
        return True
    owed = _urplasma_owed_seconds(u_seconds, r_seconds, target_share)
    return owed + 1e-6 >= 0.5 * max(1.0, float(next_run_seconds))


def _waiting_research_action(lab: PlanetState, entry: ResearchQueueEntry, wait_s: float, reason: str) -> PlannedAction:
    return PlannedAction(
        priority="P2",
        kind="RESEARCH",
        planet_id=int(lab.planet_id),
        planet_coords=str(lab.coords or ""),
        target_id=entry.target_id,
        target_name=entry.research_name,
        target_level=entry.target_level,
        cost=entry.cost,
        missing=entry.missing,
        wait_seconds=round(wait_s, 1),
        reason=reason,
        executable_now=False,
    )


def _select_free_lab_action(
    state: GameState,
    config: object,
    *,
    share: float,
    u_s: float,
    r_s: float,
    du_s: float,
    max_idle_m: float,
    pct_txt: str,
    space_pass_status: Mapping[str, object] | None,
    lab: PlanetState,
    ur_act: PlannedAction | None,
    picked_entry: ResearchQueueEntry | None,
    waiting_blocker: ResearchQueueEntry | None,
    wait_s: float | None,
    pick_why: str,
    co_lbl: str,
    eff_now: float,
    meta: dict[str, object],
) -> PlannedAction | None:
    co_prio = (
        "P1"
        if picked_entry is not None
        and any(tok in str(picked_entry.reason or "") for tok in ("Research program", "Horizon optimizer"))
        else "P2"
    )
    co_act = (
        entry_to_planned_research_action(lab, picked_entry, reason=pick_why, priority=co_prio)
        if picked_entry is not None
        else None
    )
    hold_red_s = needed_research_seconds_for_hold(space_pass_status, now_ts=eff_now, include_pre_window=True)
    if (
        hold_red_s > 0.0
        and active_research_remaining_seconds(state, now_ts=eff_now) < hold_red_s
        and picked_entry is not None
        and picked_entry.lab_seconds >= hold_red_s
        and share < 1.0
    ):
        meta["decision"] = f"Space Pass {hold_red_s / 86400.0:.0f}d claim-hold: {pick_why}"
        meta["next_label"] = URPLASMA_EXTRACTION_NAME if (share > 0.0 and ur_act is not None) else ""
        return entry_to_planned_research_action(lab, picked_entry, reason=pick_why, priority="P1")

    if picked_entry is not None and picked_entry.entry_class == "A" and share < 1.0:
        meta["decision"] = f"Required unlock: {pick_why}"
        meta["next_label"] = URPLASMA_EXTRACTION_NAME if (share > 0.0 and ur_act is not None) else co_lbl
        return co_act

    if share <= 0.0:
        if co_act is not None:
            meta["decision"] = f"{pick_why} (Urplasma share 0%)"
            return co_act
        if waiting_blocker is not None and wait_s is not None:
            meta["decision"] = pick_why
            return _waiting_research_action(lab, waiting_blocker, wait_s, pick_why)
        return None

    if should_pick_urplasma_extraction(u_s, r_s, share, next_run_seconds=du_s):
        if ur_act is not None:
            meta["decision"] = f"Urplasma owed >= 0.5 run ({pct_txt})"
            meta["next_label"] = co_lbl or URPLASMA_EXTRACTION_NAME
            return ur_act
        if co_act is not None:
            meta["decision"] = f"Normal research ({pick_why}; lab < 10 or extraction unavailable)"
            return co_act
        if waiting_blocker is not None and wait_s is not None:
            meta["decision"] = pick_why
            return _waiting_research_action(lab, waiting_blocker, wait_s, pick_why)
        return None

    if co_act is not None:
        meta["decision"] = f"{pick_why} ({pct_txt})"
        meta["next_label"] = URPLASMA_EXTRACTION_NAME if ur_act is not None else co_lbl
        return co_act
    if waiting_blocker is not None and wait_s is not None and wait_s <= max(0.0, max_idle_m) * 60.0:
        meta["decision"] = pick_why
        meta["next_label"] = f"{waiting_blocker.research_name} L{waiting_blocker.target_level}"
        return _waiting_research_action(lab, waiting_blocker, wait_s, pick_why)
    if ur_act is not None:
        meta["decision"] = f"Urplasma extraction (never-idle fallback; {pick_why})"
        meta["next_label"] = URPLASMA_EXTRACTION_NAME
        return ur_act
    if waiting_blocker is not None:
        meta["decision"] = pick_why
        meta["next_label"] = f"{waiting_blocker.research_name} L{waiting_blocker.target_level}"
        return _waiting_research_action(lab, waiting_blocker, wait_s or 0.0, pick_why)
    return None


def _resolve_busy_next_label(
    *,
    req_pending: bool,
    req_act: PlannedAction | None,
    u_s: float,
    r_s: float,
    share: float,
    du_s: float,
    ur_act: PlannedAction | None,
    co_lbl: str,
) -> str:
    if req_pending:
        return req_act.target_name if req_act else "Required unlock research"
    if should_pick_urplasma_extraction(u_s, r_s, share, next_run_seconds=du_s) and ur_act is not None:
        return URPLASMA_EXTRACTION_NAME
    if co_lbl:
        return co_lbl
    if ur_act is not None:
        return URPLASMA_EXTRACTION_NAME
    return ""


def _pick_candidate_never_idle(
    state: GameState,
    config: object,
    *,
    lab: PlanetState,
    busy: bool,
    max_idle_m: float,
    space_pass_status: Mapping[str, object] | None,
    planned_research_rows: Sequence[Mapping[str, object]] | None,
    ai_plan_result: Mapping[str, object] | None,
    existing_plan: Sequence[PlannedAction],
    eff_now: float,
) -> tuple[ResearchQueueEntry | None, ResearchQueueEntry | None, float | None, str]:
    defer_h = max(
        0.0,
        coerce_finite_float(
            getattr(config, "research_lab_upgrade_defer_hours", DEFAULT_LAB_UPGRADE_DEFER_HOURS),
            DEFAULT_LAB_UPGRADE_DEFER_HOURS,
        ),
    )
    next_lab_eta_s = next_planned_lab_upgrade_eta_seconds(state, lab, ai_plan_result, now_ts=eff_now)
    queue = build_research_queue(
        state, config, planned_research_rows=planned_research_rows, existing_plan=existing_plan, now_ts=eff_now
    )
    picked, wait_blocker, wait_s, pick_why = select_normal_research_candidate(
        queue,
        max_idle_minutes=max_idle_m,
        space_pass_status=space_pass_status,
        next_higher_lab_eta_s=next_lab_eta_s,
        lab_upgrade_defer_hours=defer_h,
        now_ts=eff_now,
    )
    if not busy and existing_plan:
        pad_q = build_research_queue(
            state, config, planned_research_rows=planned_research_rows, existing_plan=(), now_ts=eff_now
        )
        pad_entry, _pw, _ps, pad_why = select_normal_research_candidate(
            pad_q,
            max_idle_minutes=max_idle_m,
            space_pass_status=space_pass_status,
            next_higher_lab_eta_s=next_lab_eta_s,
            lab_upgrade_defer_hours=defer_h,
            now_ts=eff_now,
        )
        if pad_entry is not None and (
            picked is None
            or (
                (pad_entry.research_key, pad_entry.target_level) != (picked.research_key, picked.target_level)
                and pad_entry.position < picked.position
            )
        ):
            return pad_entry, wait_blocker, wait_s, f"{pad_why}; started against build reserve (lab never idle)"
    return picked, wait_blocker, wait_s, pick_why


def _init_lab_meta(
    state: GameState,
    config: object,
    urplasma_lab_ledger: Mapping[str, object] | None,
) -> tuple[float, float, float, float, float, float | None, dict[str, object]]:
    share = resolve_urplasma_lab_share(config)
    max_idle_m = max(
        0.0,
        coerce_finite_float(
            getattr(config, "research_max_idle_minutes", DEFAULT_MAX_IDLE_MINUTES), DEFAULT_MAX_IDLE_MINUTES
        ),
    )
    u_s, r_s = _ledger_seconds(urplasma_lab_ledger, share)
    tot_s = u_s + r_s
    realized = (u_s / tot_s) if tot_s > 0.0 else None
    offer_16 = _research_offer_by_id(state, URPLASMA_EXTRACTION_ID)
    raw_du = coerce_finite_float(getattr(offer_16, "duration_seconds", 0.0) if offer_16 is not None else 0.0, 0.0)
    du_s = raw_du if raw_du > 0.0 else DEFAULT_URPLASMA_DURATION_S
    meta: dict[str, object] = {
        "target_share": round(share, 4),
        "u_seconds": round(u_s, 1),
        "r_seconds": round(r_s, 1),
        "realized_share": round(realized, 4) if realized is not None else None,
        "urplasma_turn": should_pick_urplasma_extraction(u_s, r_s, share, next_run_seconds=du_s),
        "decision": "",
        "next_label": "",
    }
    return share, max_idle_m, u_s, r_s, du_s, realized, meta


def plan_balanced_lab_research(
    state: GameState,
    config: object,
    *,
    planned_research_rows: Sequence[Mapping[str, object]] | None = None,
    urplasma_lab_ledger: Mapping[str, object] | None = None,
    space_pass_status: Mapping[str, object] | None = None,
    ai_plan_result: Mapping[str, object] | None = None,
    existing_plan: Sequence[PlannedAction] = (),
    research_queue_busy: bool | None = None,
    lab_planet: PlanetState | None = None,
    now_ts: float | None = None,
) -> tuple[PlannedAction | None, dict[str, object]]:
    """Arbitrate single global research slot between numbered Class A/B queue and extraction."""
    eff_now = float(now_ts) if now_ts is not None else time.time()
    share, max_idle_m, u_s, r_s, du_s, realized, meta = _init_lab_meta(state, config, urplasma_lab_ledger)
    if not bool(getattr(config, "allow_research", True)):
        return None, meta
    busy = (
        research_program.is_research_running(state, now_ts=now_ts)
        if research_queue_busy is None
        else bool(research_queue_busy)
    )
    lab = research_program.select_lab_planet(state) if lab_planet is None else lab_planet
    if lab is None:
        return None, meta
    req_pending, req_act = resolve_required_unlock_research_action(
        state, config, lab_planet=lab, existing_plan=existing_plan, now_ts=eff_now
    )
    picked_entry, waiting_blocker, wait_s, pick_why = _pick_candidate_never_idle(
        state,
        config,
        lab=lab,
        busy=busy,
        max_idle_m=max_idle_m,
        space_pass_status=space_pass_status,
        planned_research_rows=planned_research_rows,
        ai_plan_result=ai_plan_result,
        existing_plan=existing_plan,
        eff_now=eff_now,
    )
    co_lbl = f"{picked_entry.research_name} L{picked_entry.target_level}" if picked_entry is not None else ""
    pct_txt = (
        f"{round(realized * 100.0):d}%/{round(share * 100.0):d}%"
        if realized is not None
        else f"0%/{round(share * 100.0):d}%"
    )
    ur_act = _build_extraction_action(
        state, config, lab=lab, check_required=False, share_label=f" (0 resources, Urplasma share {pct_txt})"
    )
    if busy:
        meta["next_label"] = _resolve_busy_next_label(
            req_pending=req_pending,
            req_act=req_act,
            u_s=u_s,
            r_s=r_s,
            share=share,
            du_s=du_s,
            ur_act=ur_act,
            co_lbl=co_lbl,
        )
        return None, meta
    if req_pending and req_act is not None:
        meta["decision"] = "Required unlock preempts Urplasma share"
        meta["next_label"] = URPLASMA_EXTRACTION_NAME if (share > 0.0 and ur_act is not None) else (co_lbl or "")
        return req_act, meta
    picked = _select_free_lab_action(
        state,
        config,
        share=share,
        u_s=u_s,
        r_s=r_s,
        du_s=du_s,
        max_idle_m=max_idle_m,
        pct_txt=pct_txt,
        space_pass_status=space_pass_status,
        lab=lab,
        ur_act=ur_act,
        picked_entry=picked_entry,
        waiting_blocker=waiting_blocker,
        wait_s=wait_s,
        pick_why=pick_why,
        co_lbl=co_lbl,
        eff_now=eff_now,
        meta=meta,
    )
    return picked, meta


__all__ = [
    "DEFAULT_URPLASMA_LAB_SHARE",
    "URPLASMA_EXTRACTION_ID",
    "URPLASMA_EXTRACTION_KEY",
    "URPLASMA_EXTRACTION_MIN_LAB_LEVEL",
    "URPLASMA_EXTRACTION_NAME",
    "URPLASMA_EXTRACTION_REWARD_UP",
    "URPLASMA_EXTRACTION_SLUG",
    "URPLASMA_RESEARCH_REASON_PREFIX",
    "VALUED_ENGINE_KEYS",
    "VALUED_ENGINE_MAX_HOURS",
    "compute_hub_research_reserve_costs",
    "has_pending_colony_ship_research_unlock",
    "is_required_unlock_research_pending",
    "plan_balanced_lab_research",
    "plan_urplasma_research_action",
    "rank_valued_normal_research_candidates",
    "resolve_required_unlock_research_action",
    "resolve_urplasma_lab_share",
    "select_valued_normal_research_action",
    "should_pick_urplasma_extraction",
]
