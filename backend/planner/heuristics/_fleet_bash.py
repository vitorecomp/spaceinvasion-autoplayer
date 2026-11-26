"""Scanned-system normalization and Bash tracker hydration for fleet mission planning."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import re

from backend.combat.flight import BashTracker, normalize_coords
from backend.combat.specs import spacia_attack_limit_for_specs
from backend.core import catalog
from backend.core.bash_arrivals import (
    BASH_LAUNCH_SKEW_SECONDS,
    BASH_LOOKBACK_SECONDS,
    BASH_WINDOW_SECONDS,
    BashRaidInput,
    extract_outbound_attack_finishes,
    infer_battle_tz_offset_seconds,
    reconcile_bash_arrivals,
    resolve_battle_impact_ts,
)
from backend.core.config import StrategyConfig
from backend.core.model import GameState
from backend.core.planet_limit import resolve_effective_max_planets
from backend.core.target_blocks import (
    CANT_BE_ATTACKED_BLOCK_SECONDS,
    is_cant_be_attacked_reason,
    is_target_cant_attack_blocked,
)
from backend.core.universe_profile import resolve_universe_profile
from backend.planner.heuristics._common import (
    _parse_gal_sys_pos,
    _safe_strategy_float,
    _safe_strategy_str,
)


def _count_qualified_colony_coords(
    raid_targets: Sequence[object],
    own_coords: set[str],
    min_colony_fields: int,
) -> int:
    """Count distinct uninhabited coordinates meeting `min_colony_fields`."""
    qualified: set[str] = set()
    for raw_pre in raid_targets:
        if not isinstance(raw_pre, Mapping) or bool(raw_pre.get("discarded", False)):
            continue
        c_pre = catalog.safe_key(raw_pre.get("coords") or raw_pre.get("target_coords") or "").strip()
        if not c_pre:
            continue
        nc_pre = normalize_coords(c_pre)
        if not nc_pre or nc_pre in own_coords or bool(raw_pre.get("is_spacia", False)):
            continue
        sc_pre = catalog.safe_key(raw_pre.get("status_color") or "").strip().lower()
        ow_pre = catalog.safe_key(raw_pre.get("owner") or "").strip()
        raw_uf = raw_pre.get("uninhabited_fields")
        uf_pre = catalog.safe_optional_int(raw_uf, None) if raw_uf is not None else None
        raw_cmax = raw_pre.get("colonize_max_fields")
        cmax_pre = catalog.safe_optional_int(raw_cmax, None) if raw_cmax is not None else None
        eff_qual_f = (
            uf_pre
            if (uf_pre is not None and uf_pre > 0)
            else (cmax_pre if (cmax_pre is not None and cmax_pre > 0) else None)
        )
        if (sc_pre == "free" or (not ow_pre and eff_qual_f is not None)) and eff_qual_f is not None:
            if eff_qual_f >= min_colony_fields:
                qualified.add(nc_pre)
    return len(qualified)


def _parse_scanned_systems(scanned_systems: Mapping[str, float] | None) -> dict[str, float]:
    """Normalize `GG:SSS` keys from `scanned_systems` to latest scan timestamp."""
    scanned_map: dict[str, float] = {}
    if not isinstance(scanned_systems, Mapping):
        return scanned_map
    for raw_sys, raw_ts in scanned_systems.items():
        m_sys = re.search(r"(\d{1,2})\s*:\s*(\d{1,3})", catalog.safe_key(raw_sys), re.ASCII)
        if m_sys:
            skey = f"{int(m_sys.group(1)):02d}:{int(m_sys.group(2)):03d}"
            scanned_map[skey] = max(scanned_map.get(skey, 0.0), _safe_strategy_float(raw_ts, 0.0))
    return scanned_map


def _record_bash_blocks_from_source(
    rs_src: Mapping[str, object],
    bash_tracker: BashTracker,
    ref_now: float,
    skew_max: float,
    max_until_ts: float,
    *,
    target_rows_by_coords: Mapping[str, Mapping[str, object]] | None = None,
) -> None:
    rows_map = target_rows_by_coords or {}
    raw_bt = rs_src.get("blocked_targets")
    if isinstance(raw_bt, Mapping):
        for bk, bv in raw_bt.items():
            bk_s = catalog.safe_key(bk).strip()
            if not bk_s:
                continue
            nc_bk = normalize_coords(bk_s)
            if isinstance(bv, Mapping):
                b_until = _safe_strategy_float(bv.get("blocked_until_ts"), 0.0)
                b_last_ts = _safe_strategy_float(
                    bv.get("last_blocked_ts") if bv.get("last_blocked_ts") is not None else bv.get("blocked_ts"),
                    0.0,
                )
                b_reason = _safe_strategy_str(bv.get("reason") or bv.get("block_reason"))
                bv_scan_ts = _safe_strategy_float(bv.get("last_scanned_ts"), 0.0)
            else:
                b_until = _safe_strategy_float(bv, 0.0)
                b_last_ts = 0.0
                b_reason = ""
                bv_scan_ts = 0.0
            is_cant_atk = is_cant_be_attacked_reason(b_reason)
            if (b_last_ts > 0.0 and b_last_ts > skew_max) or (
                b_last_ts <= 0.0 and not is_cant_atk and b_until > max_until_ts
            ):
                continue
            t_row = rows_map.get(nc_bk)
            eff_scan_ts = max(bv_scan_ts, _safe_strategy_float((t_row or {}).get("last_scanned_ts"), 0.0))
            if is_target_cant_attack_blocked(
                blocked_until_ts=b_until,
                block_reason=b_reason,
                last_blocked_ts=b_last_ts,
                last_scanned_ts=eff_scan_ts,
                status_color=(t_row or {}).get("status_color", ""),
                owner=(t_row or {}).get("owner", ""),
                is_spacia=(t_row or {}).get("is_spacia", False),
                now_ts=ref_now,
            ):
                eff_until = max(b_until, ref_now + CANT_BE_ATTACKED_BLOCK_SECONDS) if is_cant_atk else b_until
                bash_tracker.record_block(nc_bk, eff_until, reason=b_reason)
    raw_bb = rs_src.get("bash_blocks")
    if isinstance(raw_bb, Sequence) and not isinstance(raw_bb, (str, bytes)):
        for brow in raw_bb:
            if not isinstance(brow, Mapping):
                continue
            bc_s = catalog.safe_key(brow.get("target_coords") or brow.get("coords") or "").strip()
            b_until = _safe_strategy_float(brow.get("blocked_until_ts"), 0.0)
            b_ts = _safe_strategy_float(
                brow.get("blocked_ts") if brow.get("blocked_ts") is not None else brow.get("last_blocked_ts"),
                0.0,
            )
            b_reason_bb = _safe_strategy_str(brow.get("reason"))
            if (b_ts > 0.0 and b_ts > skew_max) or (
                b_ts <= 0.0 and not is_cant_be_attacked_reason(b_reason_bb) and b_until > max_until_ts
            ):
                continue
            if bc_s and b_until > ref_now:
                bash_tracker.record_block(normalize_coords(bc_s), b_until, reason=b_reason_bb)


def _collect_battle_impacts_from_sources(
    stats_sources: Sequence[Mapping[str, object]],
    *,
    lookback_cutoff: float,
) -> list[tuple[str, float]]:
    raw_rows: list[tuple[str, str, float]] = []
    seen_keys: set[tuple[str, str, float]] = set()
    for rs_src in stats_sources:
        raw_brs = rs_src.get("battle_reports")
        if not isinstance(raw_brs, Sequence) or isinstance(raw_brs, (str, bytes)):
            continue
        for brow in raw_brs:
            if not isinstance(brow, Mapping):
                continue
            coords = normalize_coords(catalog.safe_key(brow.get("target_coords") or brow.get("coords") or "").strip())
            if not coords:
                continue
            dt_txt = _safe_strategy_str(brow.get("msg_date_text"))
            read_ts = _safe_strategy_float(brow.get("ts"), 0.0)
            if read_ts <= 0.0 and not dt_txt:
                continue
            dedup = (coords, dt_txt, round(read_ts, 3))
            if dedup in seen_keys:
                continue
            seen_keys.add(dedup)
            raw_rows.append((coords, dt_txt, read_ts))
    if not raw_rows:
        return []
    tz_offset = infer_battle_tz_offset_seconds([(dt_txt, read_ts) for _, dt_txt, read_ts in raw_rows])
    impacts: list[tuple[str, float]] = []
    for coords, dt_txt, read_ts in raw_rows:
        impact = resolve_battle_impact_ts(dt_txt, read_ts, tz_offset)
        if impact > 0.0 and impact >= lookback_cutoff:
            impacts.append((coords, impact))
    return impacts


def _collect_target_rows_by_coords(state: GameState) -> dict[str, Mapping[str, object]]:
    out: dict[str, Mapping[str, object]] = {}
    for row in getattr(state, "raid_targets", None) or ():
        if isinstance(row, Mapping):
            rc = normalize_coords(catalog.safe_key(row.get("coords") or row.get("target_coords") or ""))
            if rc:
                out[rc] = row
    return out


def _extract_raid_inputs_from_source(
    rs_src: Mapping[str, object],
    *,
    ref_now: float,
    skew_max: float,
    lookback_cutoff: float,
    seen_hist_keys: set[tuple[str, float]],
    latest_battle_by_sys: dict[str, float],
    raid_inputs: list[BashRaidInput],
    row_seq: int,
) -> int:
    raw_hist = rs_src.get("history")
    if not isinstance(raw_hist, Sequence) or isinstance(raw_hist, (str, bytes)):
        return row_seq
    for hrow in raw_hist:
        if not isinstance(hrow, Mapping):
            continue
        raw_hc = catalog.safe_key(hrow.get("target_coords") or hrow.get("coords") or "").strip()
        if not raw_hc:
            continue
        norm_hc = normalize_coords(raw_hc)
        raw_hts = (
            hrow.get("attacked_ts")
            if hrow.get("attacked_ts") is not None
            else (hrow.get("ts") if hrow.get("ts") is not None else hrow.get("timestamp"))
        )
        hts = _safe_strategy_float(raw_hts, 0.0)
        if hts <= 0.0 or hts > skew_max:
            continue
        h_gal, h_sys, _ = _parse_gal_sys_pos(norm_hc)
        h_skey = f"{h_gal:02d}:{h_sys:03d}"
        latest_battle_by_sys[h_skey] = max(latest_battle_by_sys.get(h_skey, 0.0), hts)
        dedup_k = (norm_hc, round(hts, 3))
        if dedup_k in seen_hist_keys:
            continue
        seen_hist_keys.add(dedup_k)
        if lookback_cutoff <= hts <= skew_max:
            raw_arr = hrow.get("arrival_ts") if hrow.get("arrival_ts") is not None else hrow.get("expected_arrival_ts")
            arr_f = _safe_strategy_float(raw_arr, 0.0)
            raid_inputs.append(
                BashRaidInput(
                    target_coords=norm_hc,
                    launch_ts=min(hts, ref_now) if ref_now > 0.0 else hts,
                    is_exempt=bool(hrow.get("is_exempt", False)),
                    stored_arrival_ts=arr_f if arr_f > hts else None,
                    row_index=row_seq,
                )
            )
            row_seq += 1
    return row_seq


def _hydrate_bash_tracker(
    state: GameState,
    raid_stats: Mapping[str, object] | None,
    ref_now: float,
) -> tuple[BashTracker, dict[str, float], list[Mapping[str, object]]]:
    """Hydrate `BashTracker` (arrival-indexed 24h window) and `latest_battle_by_sys` from state & `raid_stats`."""
    bash_tracker = BashTracker(
        spacia_max_24h=spacia_attack_limit_for_specs(getattr(state, "specs", None)),
        bash_rule_mode=resolve_universe_profile(state=state).bash_rule_mode,
    )
    latest_battle_by_sys: dict[str, float] = {}
    stats_sources: list[Mapping[str, object]] = []
    state_rs = getattr(state, "raid_stats", None)
    if isinstance(state_rs, Mapping):
        stats_sources.append(state_rs)
    if isinstance(raid_stats, Mapping) and raid_stats is not state_rs:
        stats_sources.append(raid_stats)
    raid_inputs: list[BashRaidInput] = []
    seen_hist_keys: set[tuple[str, float]] = set()
    skew_max = (ref_now + BASH_LAUNCH_SKEW_SECONDS) if ref_now > 0.0 else float("inf")
    lookback_cutoff = (ref_now - BASH_LOOKBACK_SECONDS) if ref_now > 0.0 else 0.0
    max_until_ts = (ref_now + BASH_WINDOW_SECONDS * 2.0) if ref_now > 0.0 else float("inf")
    target_rows_by_coords = _collect_target_rows_by_coords(state)
    row_seq = 0
    for rs_src in stats_sources:
        row_seq = _extract_raid_inputs_from_source(
            rs_src,
            ref_now=ref_now,
            skew_max=skew_max,
            lookback_cutoff=lookback_cutoff,
            seen_hist_keys=seen_hist_keys,
            latest_battle_by_sys=latest_battle_by_sys,
            raid_inputs=raid_inputs,
            row_seq=row_seq,
        )
        _record_bash_blocks_from_source(
            rs_src,
            bash_tracker,
            ref_now,
            skew_max,
            max_until_ts,
            target_rows_by_coords=target_rows_by_coords,
        )

    own_coords = {
        normalize_coords(p.coords) for p in (getattr(state, "planets", None) or ()) if getattr(p, "coords", None)
    }
    battle_impacts = _collect_battle_impacts_from_sources(stats_sources, lookback_cutoff=lookback_cutoff)
    outbound_finishes = extract_outbound_attack_finishes(
        getattr(state, "active_queues", None),
        now_ts=ref_now,
        own_coords=own_coords,
    )
    resolved = reconcile_bash_arrivals(
        raid_inputs,
        battle_impacts,
        outbound_finishes=outbound_finishes,
        ref_now=ref_now,
        include_unmatched_outbound=True,
    )
    # A raid on a Spacia counts toward its 24-hour attack limit even when its row says exempt:
    # rows written before 2026-11-21 marked every Spacia raid exempt.
    spacia = {
        normalize_coords(catalog.safe_key(row.get("coords") or row.get("target_coords") or ""))
        for row in (getattr(state, "raid_targets", None) or ())
        if isinstance(row, Mapping) and row.get("is_spacia")
    }
    window_cutoff = (ref_now - BASH_WINDOW_SECONDS) if ref_now > 0.0 else 0.0
    for item in resolved:
        if item.arrival_ts < window_cutoff:
            continue
        if not item.is_exempt or item.target_coords in spacia:
            bash_tracker.record_attack(item.target_coords, timestamp=item.launch_ts, arrival_ts=item.arrival_ts)
    return bash_tracker, latest_battle_by_sys, stats_sources


def _resolve_ctx_max_planets(cfg: StrategyConfig, raid_stats: object) -> int:
    rs_map = raid_stats if isinstance(raid_stats, Mapping) else {}
    raw_uni = rs_map.get("universe_status")
    raw_cap = rs_map.get("refusal_cap")
    return resolve_effective_max_planets(
        cfg,
        universe_status=raw_uni if isinstance(raw_uni, Mapping) else None,
        refusal_cap=raw_cap
        if (isinstance(raw_cap, Mapping) or (isinstance(raw_cap, int) and not isinstance(raw_cap, bool)))
        else None,
    )
