"""Galaxy/raid target classification into debris, colony, spy, and attack candidates."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from backend.combat.cargo import (
    extract_target_debris_components,
    extract_target_debris_resources,
    fleet_cargo_capacity,
)
from backend.combat.flight import normalize_coords
from backend.combat.raid_risk import is_raid_risk_reason
from backend.combat.scanner import resolve_home_galaxy
from backend.combat.simulator import CombatReport
from backend.combat.slot_yardstick import extract_recycle_median_rph_48h
from backend.core import catalog
from backend.core.config import StrategyConfig
from backend.core.target_blocks import (
    CANT_BE_ATTACKED_BLOCK_SECONDS,
    is_cant_be_attacked_reason,
    is_target_cant_attack_blocked,
)
from backend.planner.heuristics._common import (
    _parse_gal_sys_pos,
    _safe_strategy_float,
    _safe_strategy_int,
    _safe_strategy_str,
)
from backend.planner.heuristics._fleet_context import (
    _AttackEntry,
    _DebrisEntry,
    _EventPlanetEntry,
    _FleetContext,
    _TargetSlot,
)
from backend.planner.heuristics._fleet_harvest import estimate_ready_harvest_demand
from backend.planner.heuristics._fleet_harvest_demand import build_yardstick_base_slots
from backend.planner.heuristics._fleet_helper_builds import (
    _classify_free_colony_slot,
    _ColonizeSortKey,
    _ColonySpySortKey,
)
from backend.planner.heuristics._fleet_raid_rules import is_stage0_enabled
from backend.planner.heuristics._fleet_spy_policy import (
    _build_spy_context_meta,
    _handle_occupied_spy,
    _merge_spy_actions_with_budget,
    _RawSpyEntry,
    _SpyContextMeta,
)
from backend.planner.heuristics._fleet_spy_policy import (
    _SpySortKey as _SpySortKey,
)
from backend.planner.heuristics._fleet_target_stock import (
    _parse_clean_units,
    resolve_target_stock_and_risk,
)
from backend.planner.heuristics._types import PlannedAction


@dataclass(frozen=True)
class _TargetScanResults:
    spy_actions: list[tuple[_SpySortKey, PlannedAction]]
    colony_spy_actions: list[tuple[_ColonySpySortKey, PlannedAction]]
    colonize_actions: list[tuple[_ColonizeSortKey, PlannedAction]]
    debris_entries: list[_DebrisEntry]
    attack_entries: list[_AttackEntry]
    event_planet_entries: list[_EventPlanetEntry] = ()  # type: ignore[assignment]


def _classify_occupied_target(
    raw: Mapping[str, object],
    coords: str,
    norm_coords: str,
    pos: int,
    owner: str,
    pname: str,
    status_color: str,
    is_spacia: bool,
    raw_blocked_until: float,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    meta: _SpyContextMeta,
    unspied_spies: list[_RawSpyEntry],
    respy_spies: list[_RawSpyEntry],
    attack_entries: list[_AttackEntry],
) -> None:
    alt_name = catalog.safe_key(raw.get("name") or "")
    if not is_spacia and not owner and not pname and not alt_name:
        return
    if (
        is_stage0_enabled(cfg)
        and not ctx.tutorial_fight_pending
        and not ctx.tutorial_spy_pending
        and not is_spacia
        and status_color == "yellow"
        and _parse_gal_sys_pos(norm_coords)[0] != resolve_home_galaxy(ctx.state)
    ):
        return
    clean_fleet = _parse_clean_units(raw.get("fleet"))
    clean_defense = _parse_clean_units(raw.get("defense"))
    tr = resolve_target_stock_and_risk(
        raw, norm_coords, status_color, is_spacia, raw_blocked_until, clean_fleet, clean_defense, ctx, meta
    )
    eligible_target = is_spacia or status_color == "yellow" or (cfg.allow_pvp_in_az and status_color == "light_red")
    tag = "Spacia" if is_spacia else ("Inactive" if status_color == "yellow" else status_color.title())
    target_label = f"{coords} ({owner or pname or alt_name or tag})"
    slot = _TargetSlot(
        coords=norm_coords, position=pos, name=pname, owner=owner, status_color=status_color, is_spacia=is_spacia
    )

    if (
        ctx.pools.can_plan_spy
        and tr.can_spy_now
        and (ctx.tutorial_spy_pending or not ctx.tutorial_fight_pending)
        and eligible_target
        and (ctx.tutorial_spy_pending or not tr.has_intel or tr.stale_intel or tr.need_clean_spy_after_loss)
    ):
        if _handle_occupied_spy(
            raw,
            coords,
            norm_coords,
            slot,
            tag,
            target_label,
            tr.spied_ts,
            tr.spied_res,
            tr.res,
            clean_fleet,
            clean_defense,
            tr.has_intel,
            tr.stale_intel or tr.need_clean_spy_after_loss,
            is_spacia,
            status_color,
            cfg,
            ctx,
            meta,
            unspied_spies,
            respy_spies,
        ):
            return
    if tr.has_raid_risk or not tr.can_attack_now or (tr.aged_out_restored and tr.stale_intel):
        return
    if tr.unaged_res.is_zero() and not tr.spied_res.is_zero():
        return  # own raids took all that was known: an empty stock must not read as an unknown one
    report = CombatReport(
        target_coords=norm_coords,
        owner=owner,
        resources=tr.unaged_res,
        fleet=clean_fleet,
        defense=clean_defense,
        is_spacia=is_spacia,
    )
    attack_entries.append(
        _AttackEntry(
            norm_coords,
            slot,
            report,
            tag,
            target_label,
            tr.unaged_res,
            defence_hidden=tr.defence_hidden,
            has_known_mines=tr.has_known_mines,
        )
    )


def _record_target_telemetry_and_debris(
    raw: Mapping[str, object],
    norm_coords: str,
    skey: str,
    owner: str,
    pname: str,
    ctx: _FleetContext,
    seen_recycle_coords: set[str],
    debris_entries: list[_DebrisEntry],
) -> float:
    raw_scanned_ts = _safe_strategy_float(raw.get("last_scanned_ts"), 0.0)
    if raw_scanned_ts > 0.0:
        ctx.scanned_map[skey] = max(ctx.scanned_map.get(skey, 0.0), raw_scanned_ts)
    raw_last_atk = max(
        _safe_strategy_float(raw.get("last_attack_ts"), 0.0),
        _safe_strategy_float(raw.get("last_attacked_ts"), 0.0),
    )
    if raw_last_atk > 0.0:
        ctx.latest_battle_by_sys[skey] = max(ctx.latest_battle_by_sys.get(skey, 0.0), raw_last_atk)
    raw_blocked_until = _safe_strategy_float(raw.get("blocked_until_ts"), 0.0)
    raw_block_reason = _safe_strategy_str(raw.get("block_reason"))
    raw_last_blocked = _safe_strategy_float(raw.get("last_blocked_ts"), 0.0)
    eff_scanned_ts = raw_scanned_ts if raw_scanned_ts > 0.0 else ctx.scanned_map.get(skey, 0.0)
    is_blk_active = is_target_cant_attack_blocked(
        blocked_until_ts=raw_blocked_until,
        block_reason=raw_block_reason,
        last_blocked_ts=raw_last_blocked,
        last_scanned_ts=eff_scanned_ts,
        status_color=raw.get("status_color", ""),
        owner=owner,
        is_spacia=bool(raw.get("is_spacia", False)),
        now_ts=ctx.ref_now,
    )
    eff_blocked_until = 0.0
    if is_blk_active:
        eff_blocked_until = (
            max(raw_blocked_until, ctx.ref_now + CANT_BE_ATTACKED_BLOCK_SECONDS)
            if is_cant_be_attacked_reason(raw_block_reason)
            else raw_blocked_until
        )
        # Keep local raid-risk blocks out of BashTracker so SPY cooldown stays independent from ATTACK blocking.
        if not is_raid_risk_reason(raw_block_reason):
            ctx.bash_tracker.record_block(norm_coords, eff_blocked_until, reason=raw_block_reason)
    if bool(raw.get("has_debris", False)) and ctx.pools.has_recyclers and norm_coords not in seen_recycle_coords:
        raw_known = extract_target_debris_resources(raw)
        raw_comp = extract_target_debris_components(raw)
        inflight_s11 = ctx.in_flight_recycle_s11.get(norm_coords, 0)
        if inflight_s11 == 0:
            rem_debris = raw_known
            rem_comp = raw_comp
            allow_deb = True
        elif inflight_s11 > 0 and raw_known > 0:
            miner_spec = _safe_strategy_int(ctx.state.specs.get("miner", 0), 0)
            per_rec_cap = max(1, fleet_cargo_capacity({"s11": 1}, miner_spec_level=miner_spec))
            rem_debris = raw_known - inflight_s11 * per_rec_cap
            allow_deb = rem_debris > 0
            if allow_deb and raw_comp is not None and raw_known > 0:
                frac = rem_debris / float(raw_known)
                rem_comp = (
                    round(raw_comp[0] * frac),
                    round(raw_comp[1] * frac),
                    round(raw_comp[2] * frac),
                    round(raw_comp[3] * frac),
                )
            else:
                rem_comp = None
        else:
            rem_debris = 0
            rem_comp = None
            allow_deb = False
        if allow_deb:
            seen_recycle_coords.add(norm_coords)
            debris_entries.append(
                _DebrisEntry(
                    norm_coords,
                    owner,
                    pname,
                    rem_debris,
                    rem_comp,
                    is_special_rubble=bool(raw.get("is_special_rubble", False)),
                )
            )
    return eff_blocked_until


def _build_respy_meta(
    cfg: StrategyConfig,
    ctx: _FleetContext,
    colony_spy_actions: list[tuple[_ColonySpySortKey, PlannedAction]],
    debris_entries: list[_DebrisEntry],
    has_occupied: bool,
) -> _SpyContextMeta:
    if not (has_occupied and debris_entries and extract_recycle_median_rph_48h(ctx.state) > 0.0):
        return _build_spy_context_meta(cfg, ctx)
    res_spy_cfg = max(0, _safe_strategy_int(getattr(cfg, "reserved_spy_slots", 1), 1))
    spy_only_res = bool(getattr(cfg, "spy_reserved_slots_only", False))
    spy_pids = {
        sa.planet_id for _, sa in colony_spy_actions if sa.executable_now or cfg.allow_galaxy_scan or cfg.allow_colonize
    }
    if ctx.pools.can_plan_spy and ctx.pools.probe_planet is not None and (cfg.allow_galaxy_scan or cfg.allow_raids):
        spy_pids.add(ctx.pools.probe_planet.planet_id)
    prelim_slots = build_yardstick_base_slots(ctx.state, cfg, ctx, res_spy_cfg, spy_only_res, spy_pids)
    harvest_demand = estimate_ready_harvest_demand(ctx.state, cfg, ctx, prelim_slots, debris_entries)
    return _build_spy_context_meta(cfg, ctx, slots=prelim_slots, harvest_demand=harvest_demand)


def _maybe_record_event_planet(
    raw: Mapping[str, object],
    norm_coords: str,
    seen_event_coords: set[str],
    event_planet_entries: list[_EventPlanetEntry],
) -> bool:
    is_ev_planet = bool(raw.get("is_event_planet", False))
    if is_ev_planet and norm_coords not in seen_event_coords:
        seen_event_coords.add(norm_coords)
        raw_seen = (
            raw.get("event_last_seen_ts") if raw.get("event_last_seen_ts") is not None else raw.get("last_seen_ts")
        )
        event_planet_entries.append(
            _EventPlanetEntry(
                norm_coords=norm_coords,
                image=catalog.safe_key(raw.get("event_planet_image") or ""),
                cooldown_until_ts=_safe_strategy_float(raw.get("event_cooldown_until_ts"), 0.0),
                last_seen_ts=_safe_strategy_float(raw_seen, 0.0),
            )
        )
    return is_ev_planet


def _collect_target_candidates(
    cfg: StrategyConfig,
    ctx: _FleetContext,
) -> _TargetScanResults:
    """Scan `state.raid_targets` to collect debris, colony, spy, and attack candidates."""
    unspied_spies: list[_RawSpyEntry] = []
    respy_spies: list[_RawSpyEntry] = []
    colony_spy_actions: list[tuple[_ColonySpySortKey, PlannedAction]] = []
    colonize_actions: list[tuple[_ColonizeSortKey, PlannedAction]] = []
    debris_entries: list[_DebrisEntry] = []
    attack_entries: list[_AttackEntry] = []
    event_planet_entries: list[_EventPlanetEntry] = []
    seen_recycle_coords: set[str] = set()
    seen_colony_coords: set[str] = set()
    seen_event_coords: set[str] = set()
    occupied_targets: list[tuple[Mapping[str, object], str, str, int, str, str, str, bool, float]] = []

    for raw in ctx.raid_targets:
        if not isinstance(raw, Mapping):
            continue
        coords = catalog.safe_key(raw.get("coords") or raw.get("target_coords") or "").strip()
        if not coords:
            continue
        norm_coords = normalize_coords(coords)
        t_gal, t_sys, pos = _parse_gal_sys_pos(norm_coords)
        skey = f"{t_gal:02d}:{t_sys:03d}"
        owner = catalog.safe_key(raw.get("owner") or "")
        pname = catalog.safe_key(raw.get("planet_name") or "")
        raw_blocked_until = _record_target_telemetry_and_debris(
            raw, norm_coords, skey, owner, pname, ctx, seen_recycle_coords, debris_entries
        )
        if norm_coords in ctx.own_coords or bool(raw.get("is_own_planet", False)):
            continue

        is_ev_planet = _maybe_record_event_planet(raw, norm_coords, seen_event_coords, event_planet_entries)
        is_spacia = bool(raw.get("is_spacia", False))
        explicit_color = catalog.safe_key(raw.get("status_color") or "").strip().lower()
        status_color = (
            explicit_color
            if explicit_color
            else ("purple" if is_spacia else ("light_red" if raw.get("is_inactive") is False else "yellow"))
        )
        is_free_slot = status_color == "free" or (
            not owner and (raw.get("uninhabited_fields") is not None or raw.get("colonize_max_fields") is not None)
        )
        if (
            ctx.want_colonize
            and not is_spacia
            and not is_ev_planet
            and not bool(raw.get("discarded", False))
            and is_free_slot
            and norm_coords not in seen_colony_coords
        ):
            seen_colony_coords.add(norm_coords)
            _classify_free_colony_slot(
                raw, norm_coords, t_gal, t_sys, pos, cfg, ctx, colonize_actions, colony_spy_actions
            )
            continue
        if not is_spacia and status_color in ("free", "blue", "green", "white", "purple", "dark_red"):
            continue
        occupied_targets.append(
            (raw, coords, norm_coords, pos, owner, pname, status_color, is_spacia, raw_blocked_until)
        )

    meta = _build_respy_meta(cfg, ctx, colony_spy_actions, debris_entries, bool(occupied_targets))
    for raw, coords, norm_coords, pos, owner, pname, status_color, is_spacia, raw_blocked_until in occupied_targets:
        _classify_occupied_target(
            raw,
            coords,
            norm_coords,
            pos,
            owner,
            pname,
            status_color,
            is_spacia,
            raw_blocked_until,
            cfg,
            ctx,
            meta,
            unspied_spies,
            respy_spies,
            attack_entries,
        )

    spy_actions = _merge_spy_actions_with_budget(unspied_spies, respy_spies, ctx, cfg)
    return _TargetScanResults(
        spy_actions=spy_actions,
        colony_spy_actions=colony_spy_actions,
        colonize_actions=colonize_actions,
        debris_entries=debris_entries,
        attack_entries=attack_entries,
        event_planet_entries=event_planet_entries,
    )
