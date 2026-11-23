"""Set-based SQLAlchemy read query and summary rollup for the Built & Lost Ships ledger."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import time

from sqlalchemy.orm import Session

from backend.core.catalog import cap_json_int
from backend.db.queries._ship_ledger_events import (
    load_build_and_dispatch_actions,
    load_colonize_events,
    load_combat_loss_events,
)
from backend.db.queries._ship_ledger_losses import ORDERED_SHIP_KEYS, ship_meta
from backend.db.repos._helpers import clamp_limit, round_ts, to_float, to_int


def _build_per_ship_rows(
    build_events: Sequence[Mapping[str, object]],
    loss_events: Sequence[Mapping[str, object]],
    col_count: int,
    owned_map: Mapping[str, int],
) -> list[dict[str, object]]:
    built_by_sk: dict[str, int] = {sk: 0 for sk in ORDERED_SHIP_KEYS}
    lost_by_sk: dict[str, int] = {sk: 0 for sk in ORDERED_SHIP_KEYS}
    built_sp_by_sk: dict[str, float] = {sk: 0.0 for sk in ORDERED_SHIP_KEYS}
    lost_sp_by_sk: dict[str, float] = {sk: 0.0 for sk in ORDERED_SHIP_KEYS}

    for ev in build_events:
        raw_ships = ev.get("ships")
        ships_seq = raw_ships if isinstance(raw_ships, Sequence) else ()
        ev_sp = to_float(ev.get("spice_eq"), 0.0)
        for s_it in ships_seq:
            if isinstance(s_it, Mapping):
                sk = str(s_it.get("ship_key") or "")
                cnt = to_int(s_it.get("count"), 0)
                built_by_sk[sk] = built_by_sk.get(sk, 0) + cnt
                built_sp_by_sk[sk] = built_sp_by_sk.get(sk, 0.0) + ev_sp

    for ev in loss_events:
        raw_ships = ev.get("ships")
        ships_seq = raw_ships if isinstance(raw_ships, Sequence) else ()
        for s_it in ships_seq:
            if isinstance(s_it, Mapping):
                sk = str(s_it.get("ship_key") or "")
                cnt = to_int(s_it.get("count"), 0)
                _sl, _nm, _uc, usp = ship_meta(sk)
                lost_by_sk[sk] = lost_by_sk.get(sk, 0) + cnt
                lost_sp_by_sk[sk] = lost_sp_by_sk.get(sk, 0.0) + usp * cnt

    rows: list[dict[str, object]] = []
    for sk in ORDERED_SHIP_KEYS:
        slug, name, _uc, _usp = ship_meta(sk)
        owned_n = max(0, int(owned_map.get(sk, 0) or 0))
        b_cnt = built_by_sk.get(sk, 0)
        l_cnt = lost_by_sk.get(sk, 0)
        c_cnt = col_count if sk == "s8" else 0
        rows.append(
            {
                "ship_key": sk,
                "slug": slug,
                "name": name,
                "owned_now": cap_json_int(owned_n),
                "built_count": cap_json_int(b_cnt),
                "lost_count": cap_json_int(l_cnt),
                "colonized_count": cap_json_int(c_cnt),
                "net_logged": cap_json_int(b_cnt - l_cnt - c_cnt),
                "built_spice_eq": round(built_sp_by_sk.get(sk, 0.0), 1),
                "lost_spice_eq": round(lost_sp_by_sk.get(sk, 0.0), 1),
            }
        )
    return rows


def query_ship_ledger(
    session: Session,
    *,
    own_nickname: str = "",
    owned_ships_by_key: Mapping[str, int] | None = None,
    limit: int = 500,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Assemble chronological Built / Lost / Settled ship events, per-hull totals, and KPIs."""
    eff_now = round_ts(now_ts) if now_ts is not None else time.time()
    cutoff_24h = eff_now - 86400.0
    eff_limit = clamp_limit(limit, 500, max_limit=2000)

    build_events, dispatches_by_target = load_build_and_dispatch_actions(session)
    loss_events = load_combat_loss_events(session, own_nickname=own_nickname, dispatches_by_target=dispatches_by_target)
    col_events = load_colonize_events(session)

    owned_map = owned_ships_by_key or {}
    by_ship = _build_per_ship_rows(build_events, loss_events, len(col_events), owned_map)
    all_events = [*build_events, *loss_events, *col_events]
    all_events.sort(
        key=lambda e: (to_float(e.get("ts"), 0.0), str(e.get("event_id") or "")),
        reverse=True,
    )

    tot_built_ships = sum(to_int(e.get("total_ships"), 0) for e in build_events)
    tot_lost_ships = sum(to_int(e.get("total_ships"), 0) for e in loss_events)
    tot_col_ships = len(col_events)
    summary = {
        "total_events": cap_json_int(len(all_events)),
        "built_events": cap_json_int(len(build_events)),
        "lost_events": cap_json_int(len(loss_events)),
        "colonized_events": cap_json_int(tot_col_ships),
        "total_built_ships": cap_json_int(tot_built_ships),
        "total_lost_ships": cap_json_int(tot_lost_ships),
        "total_colonized_ships": cap_json_int(tot_col_ships),
        "total_owned_ships": cap_json_int(sum(max(0, int(v or 0)) for v in owned_map.values())),
        "built_24h_ships": cap_json_int(
            sum(to_int(e.get("total_ships"), 0) for e in build_events if to_float(e.get("ts"), 0.0) >= cutoff_24h)
        ),
        "lost_24h_ships": cap_json_int(
            sum(to_int(e.get("total_ships"), 0) for e in loss_events if to_float(e.get("ts"), 0.0) >= cutoff_24h)
        ),
        "total_built_spice_eq": round(sum(to_float(e.get("spice_eq"), 0.0) for e in build_events), 1),
        "total_lost_spice_eq": round(sum(to_float(e.get("spice_eq"), 0.0) for e in loss_events), 1),
        "built_24h_spice_eq": round(
            sum(to_float(e.get("spice_eq"), 0.0) for e in build_events if to_float(e.get("ts"), 0.0) >= cutoff_24h),
            1,
        ),
        "lost_24h_spice_eq": round(
            sum(to_float(e.get("spice_eq"), 0.0) for e in loss_events if to_float(e.get("ts"), 0.0) >= cutoff_24h),
            1,
        ),
    }
    return {
        "summary": summary,
        "by_ship": by_ship,
        "events": all_events[:eff_limit],
    }


def build_empty_ship_ledger(
    *,
    owned_ships_by_key: Mapping[str, int] | None = None,
) -> dict[str, object]:
    """Build a zeroed ship ledger structure when no database session is configured."""
    owned_map = owned_ships_by_key or {}
    by_ship = _build_per_ship_rows((), (), 0, owned_map)
    return {
        "summary": {
            "total_events": 0,
            "built_events": 0,
            "lost_events": 0,
            "colonized_events": 0,
            "total_built_ships": 0,
            "total_lost_ships": 0,
            "total_colonized_ships": 0,
            "total_owned_ships": cap_json_int(sum(max(0, int(v or 0)) for v in owned_map.values())),
            "built_24h_ships": 0,
            "lost_24h_ships": 0,
            "total_built_spice_eq": 0.0,
            "total_lost_spice_eq": 0.0,
            "built_24h_spice_eq": 0.0,
            "lost_24h_spice_eq": 0.0,
        },
        "by_ship": by_ship,
        "events": [],
    }


__all__ = ["build_empty_ship_ledger", "query_ship_ledger"]
